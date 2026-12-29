#include "trace.hpp"

namespace eth {
namespace {
ParityOptions trace_options(const Json &types) {
    require(types.is_array() && types.size() <= 3, "expected at most three trace types");
    ParityOptions opts;
    for (const auto &type : types) {
        if (type == "trace")
            opts.trace = true;
        else if (type == "stateDiff")
            opts.state_diff = true;
        else if (type == "vmTrace")
            opts.vm_trace = true;
        else
            throw RpcError(-32602, "unsupported trace type");
    }
    return opts;
}

// Read only modified addresses and storage keys, before advancing the private
// replay world. A creation or deletion changes every account field.
Json state_changes(World &world, const StateDiff &diff) {
    Json out = Json::object();
    auto budget = TraceBudget::response_limit();
    auto add = [&](Address a, Json item) {
        TraceBudget::charge(budget, item);
        out[hex_data(a)] = std::move(item);
    };
    for (const auto &a : diff.deleted_accounts) {
        TraceBudget::check();
        if (auto old = world.get_account(a))
            add(a, {{"balance", {{"-", qty(old->balance)}}},
                    {"nonce", {{"-", qty(old->nonce)}}},
                    {"code", {{"-", hex_data(world.get_account_code(a))}}},
                    {"storage", Json::object()}});
    }
    for (const auto &acc : diff.modified_accounts) {
        TraceBudget::check();
        const auto old = world.get_account(acc.addr);
        auto change = [&](const std::string &from, const std::string &to) -> Json {
            if (!old)
                return {{"+", to}};
            if (from == to)
                return "=";
            return {{"*", {{"from", from}, {"to", to}}}};
        };
        auto balance = change(old ? qty(old->balance) : "", qty(acc.balance));
        auto nonce = change(old ? qty(old->nonce) : "", qty(acc.nonce));
        Json code = "=";
        if (acc.code || !old)
            code = change(old ? hex_data(world.get_account_code(acc.addr)) : "",
                          acc.code ? hex_data(*acc.code) : "0x");
        Json slots = Json::object();
        for (auto &[slot, value] : acc.modified_storage) {
            auto was = world.get_storage(acc.addr, slot);
            if (was != value)
                slots[hex_data(slot)] = change(hex_data(was), hex_data(value));
        }
        if (balance != "=" || nonce != "=" || code != "=" || !slots.empty())
            add(acc.addr, {{"balance", std::move(balance)},
                           {"nonce", std::move(nonce)},
                           {"code", std::move(code)},
                           {"storage", std::move(slots)}});
    }
    world.check();
    return out;
}

struct TracePage {
    std::set<Address> from, to;
    bool either = false;
    uint64_t skip = 0, count = UINT64_MAX;
    size_t budget = TraceBudget::response_limit();
    Json rows = Json::array();

    void filter(const Json &options) {
        require(options.is_object(), "expected trace filter");
        for (auto &[key, value] : options.items()) {
            if (key == "after" || key == "count") {
                require(value.is_number_integer(), "expected integer");
                if (!value.is_number_unsigned() && value.get<int64_t>() < 0)
                    throw RpcError(-32602, key + " must not be negative");
                (key == "after" ? skip : count) = value.get<uint64_t>();
            } else if (key == "fromAddress" || key == "toAddress") {
                require(value.is_array() && value.size() <= 1024, "expected up to 1024 addresses");
                for (const auto &item : value)
                    (key == "fromAddress" ? from : to).insert(field<Address>(item));
            } else if (key == "mode") {
                require(value == "intersection" || value == "union", "unknown filter mode");
                either = value == "union";
            } else
                require(key == "blockHash" || key == "fromBlock" || key == "toBlock",
                        "unknown trace filter field");
        }
    }

    bool matches(const Json &row) const {
        if (from.empty() && to.empty())
            return true;
        const auto &action = row.at("action");
        const auto &result = row.at("result");
        const bool sender =
            row.at("type") != "reward" &&
            from.contains(field<Address>(action.at(action.contains("address") ? "address" : "from")));
        const bool receiver =
            action.contains("to")              ? to.contains(field<Address>(action.at("to")))
            : action.contains("refundAddress") ? to.contains(field<Address>(action.at("refundAddress")))
            : action.contains("author")
                ? to.contains(field<Address>(action.at("author")))
                : result.contains("address") && to.contains(field<Address>(result.at("address")));
        return either ? sender || receiver : (from.empty() || sender) && (to.empty() || receiver);
    }

    void append(Json row) {
        TraceBudget::charge(budget, row);
        rows.push_back(std::move(row));
    }
    void accept(Json row) {
        if (!count || !matches(row))
            return;
        if (skip) {
            --skip;
            return;
        }
        --count;
        append(std::move(row));
    }
    void rewards(const Block &block) {
        const auto &h = block.h;
        if (!h.number || h.rev >= Revision::PARIS)
            return;
        const uint256 base = uint256{1000000000000000000ULL} * (h.rev < Revision::BYZANTIUM    ? 5
                                                                : h.rev < Revision::PETERSBURG ? 3
                                                                                               : 2);
        auto emit = [&](const Address &author, uint256 value, const char *type) {
            accept({{"action",
                     {{"author", hex_data(author)}, {"value", qty(value)}, {"rewardType", type}}},
                    {"result", nullptr},
                    {"subtraces", 0},
                    {"traceAddress", Json::array()},
                    {"type", "reward"},
                    {"blockNumber", h.number},
                    {"blockHash", hex_data(h.hash)},
                    {"transactionHash", nullptr},
                    {"transactionPosition", nullptr}});
        };
        emit(h.coinbase, base + block.uncles.size() * (base / 32), "block");
        for (auto &uncle : block.uncles)
            emit(uncle.coinbase, base * uint64_t(8 - (h.number - uncle.number)) / 8, "uncle");
    }
};

History prepare(Database &db, Header &h, const Rules &rules) {
    if (rules.bogota)
        throw RpcError(-32000, "Parity traces unavailable on Bogota");
    if (h.excess_blob_gas)
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    if (h.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    if (!h.number)
        return {};
    auto parent = db.header(h.parent_hash);
    h.parent_timestamp = parent.timestamp;
    return db.history(parent);
}

const Json trace_config = {{"tracer", "flatCallTracer"}};

void replay(Database &db, Hash id, const std::optional<Hash> &wanted, const ParityOptions &opts,
            TracePage &out) {
    TraceBudget::check();
    if (!db.header(id).number)
        return;
    if (!db.body_available(id))
        throw RpcError(-32000, "block body unavailable");
    auto block = db.block(id);
    auto &h = block.h;
    if (!block.txs.empty() && out.count) {
        if (h.number <= db.state_floor)
            throw RpcError(-32000, "parent state unavailable");
        const auto rules = db.chain.at(h.timestamp);
        auto history = prepare(db, h, rules);
        auto store = db.state();
        World world(store, db.header(h.parent_hash).state_root);
        size_t start = 0;
        if (wanted)
            while (start < block.txs.size() && transaction_id(block.txs[start]) != *wanted)
                ++start;
        if (start == block.txs.size())
            return;
        replay_prefix(world, h, history, rules.blob, std::span{block.txs}.first(start));
        for (size_t i = start; i < block.txs.size() && out.count; ++i) {
            const auto &raw = block.txs[i];
            auto hash = transaction_id(raw);
            auto tx = signed_transaction(raw, h.rev);
            auto item = trace_tx(world, h, history, tx, rules.blob, trace_config, !wanted, nullptr,
                                 hash, i, {.parity = &opts});
            if (opts.located) {
                for (auto &row : item.at("trace"))
                    out.accept(std::move(row));
            } else
                out.append(std::move(item));
            if (wanted)
                return;
        }
    }
    if (opts.located && !wanted)
        out.rewards(block);
}
} // namespace

Json parity_result(World &world, const Header &h, const Hash &id, size_t index,
                   const ParityOptions &opts, const TransactionReceipt &receipt, Json tree) {
    Json result = {{"output", tree.value("output", "0x")},
                   {"trace", Json::array()},
                   {"stateDiff", nullptr},
                   {"vmTrace", nullptr}};
    if (opts.remaining_gas) {
        if (uint64_t(receipt.gas_used) > *opts.remaining_gas)
            throw RpcError(-32000, "trace calls exceed gas budget");
        *opts.remaining_gas -= uint64_t(receipt.gas_used);
    }
    if (id != Hash{} && !opts.located)
        result["transactionHash"] = hex_data(id);
    if (opts.state_diff)
        result["stateDiff"] = state_changes(world, receipt.state_diff);
    if (opts.trace) {
        auto rows = flat_trace(h, id, index, tree, {{"convertParityErrors", true}});
        for (auto &row : rows) {
            if (!row.contains("result"))
                row["result"] = nullptr;
            if (row.value("error", "") == "write protection")
                row["error"] = "Mutable Call In Static Context";
            if (!opts.located)
                for (auto key : {"transactionHash", "transactionPosition", "blockHash", "blockNumber"})
                    row.erase(key);
        }
        result["trace"] = std::move(rows);
    }
    return result;
}

Json Node::parity_trace(std::string_view method, const Json &args) {
    TraceBudget request(Json::object());
    auto block_id = [&](const Json &selector) {
        auto id = resolve_tag(selector);
        if (!db.has(id))
            throw RpcError(-32001, "block " + (selector.is_string() ? str(selector) : selector.dump()) +
                                       " not found");
        return id;
    };
    const ParityOptions located{.trace = true, .located = true};
    TracePage out;
    if (method == "trace_filter") {
        require(args.size() == 1, "expected trace filter");
        const auto &filter = args.at(0);
        out.filter(filter);
        if (filter.contains("blockHash")) {
            require(!filter.contains("fromBlock") && !filter.contains("toBlock"),
                    "blockHash cannot be combined with a block range");
            const auto &hash = filter.at("blockHash");
            field<Hash>(hash);
            replay(db, block_id(hash), {}, located, out);
        } else {
            auto bound = [&](const char *key) {
                const Json tag = filter.contains(key) ? filter.at(key) : Json("latest");
                require(tag.is_string() && str(tag).size() < 66, "expected block number or tag");
                return db.header(block_id(tag)).number;
            };
            auto first = bound("fromBlock"), last = bound("toBlock");
            if (first <= last) {
                require(last - first < 1024, "trace filter limited to 1024 blocks");
                for (auto number = first; out.count; ++number) {
                    replay(db, db.canonical(number), {}, located, out);
                    if (number == last)
                        break;
                }
            }
        }
    } else if (method == "trace_block" || method == "trace_replayBlockTransactions") {
        bool replay_all = method != "trace_block";
        require(args.size() == (replay_all ? 2 : 1), "expected block and trace options");
        auto opts = replay_all ? trace_options(args.at(1)) : located;
        replay(db, block_id(args.at(0)), {}, opts, out);
    } else if (method == "trace_transaction" || method == "trace_get" ||
               method == "trace_replayTransaction") {
        require(args.size() == (method == "trace_transaction" ? 1 : 2),
                "expected transaction and trace options");
        auto opts = method == "trace_replayTransaction" ? trace_options(args.at(1)) : located;
        Json path = Json::array();
        if (method == "trace_get") {
            const auto &parts = args.at(1);
            require(parts.is_array() && parts.size() <= 1024, "invalid trace address");
            for (const auto &part : parts)
                path.push_back(payload_quantity(part));
        }
        auto hash = field<Hash>(args.at(0));
        auto id = db.transaction_block(hash);
        if (!db.has(id))
            return nullptr;
        replay(db, id, hash, opts, out);
        if (out.rows.empty())
            return nullptr;
        if (method == "trace_get") {
            for (auto &row : out.rows)
                if (row.at("traceAddress") == path)
                    return TraceBudget::finish(std::move(row));
            return nullptr;
        }
        if (method == "trace_replayTransaction")
            return TraceBudget::finish(std::move(out.rows.at(0)));
    } else {
        const bool many = method == "trace_callMany", raw = method == "trace_rawTransaction";
        const size_t required = many ? 1 : 2;
        require(args.size() == required || (!raw && args.size() == required + 1),
                "expected call, trace options and optional block");
        auto id = block_id(args.size() == required ? Json("latest") : args.at(required));
        auto header = db.header(id);
        if (header.number < db.state_floor)
            throw RpcError(-32000, "state unavailable");
        auto rules = db.chain.at(header.timestamp);
        auto history = prepare(db, header, rules);
        auto store = db.state();
        World world(store, header.state_root);
        uint64_t remaining = rpc_gas_budget();
        auto run = [&](const Json &entry) {
            TraceBudget::check();
            auto h = header;
            auto opts = trace_options(entry.at(1));
            auto &call = entry.at(0);
            Transaction tx;
            if (raw) {
                tx = signed_transaction(data_of(call), h.rev);
            } else {
                require(call.is_object(), "expected call object");
                for (auto &[k, v] : call.items())
                    require(k == "from" || k == "to" || k == "gas" || k == "value" || k == "input" ||
                                k == "data" || k == "nonce" || k == "chainId" || k == "gasPrice" ||
                                k == "maxFeePerGas" || k == "maxPriorityFeePerGas" ||
                                k == "accessList" || k == "type" || k == "maxFeePerBlobGas" ||
                                k == "blobVersionedHashes" || k == "authorizationList",
                            "unsupported call field");
                tx = parse_call(call, h, world, false);
                if (!tx.max_gas_price && !tx.max_priority_gas_price)
                    h.base_fee = 0;
                auto gas = std::min<uint64_t>(remaining, h.gas_limit);
                if (h.rev >= Revision::OSAKA)
                    gas = std::min<uint64_t>(gas, MAX_TX_GAS_LIMIT);
                if (call.contains("gas"))
                    gas = std::min(gas, u64(call.at("gas")));
                tx.gas_limit = int64_t(gas);
            }
            if (uint64_t(tx.gas_limit) > remaining)
                throw RpcError(-32000, "trace calls exceed gas budget");
            if (many)
                opts.remaining_gas = &remaining;
            return trace_tx(world, h, history, tx, rules.blob, trace_config, many, nullptr, {}, 0,
                            {.parity = &opts});
        };
        if (!many)
            return TraceBudget::finish(run(args));
        const auto &calls = args.at(0);
        require(calls.is_array() && calls.size() <= 1024, "expected at most 1024 calls");
        for (const auto &entry : calls) {
            require(entry.is_array() && entry.size() == 2, "expected call and trace options");
            out.append(run(entry));
        }
    }
    return TraceBudget::finish(std::move(out.rows));
}
} // namespace eth
