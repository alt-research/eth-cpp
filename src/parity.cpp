#include "trace.hpp"
#include "bogota.hpp"
#include "frame.hpp"
#include "orbit_evm.hpp"

namespace eth {
namespace {
// Erigon accepts a trace configuration in the positional state-map slot.
// Keep views into the original request and apply the same override rules to
// both forms before the first call of a sequence.
struct CallOverrides {
    const Json *state = nullptr;
    const Json *block = nullptr;
    bool include_precompiles = false;

    // Accept Go's case-insensitive field spellings at both levels.
    static std::string option_name(const std::string &key) {
        require(key.size() <= 64, "unknown field in trace settings");
        auto name = key;
        for (auto &ch : name)
            if (ch >= 'A' && ch <= 'Z')
                ch = char(ch + 'a' - 'A');
        return name;
    }

    CallOverrides(const Json &args, size_t index) {
        if (args.size() > index + 1 && !args.at(index + 1).is_null())
            block = &args.at(index + 1);
        if (args.size() <= index || args.at(index).is_null())
            return;
        const auto &config = args.at(index);
        require(config.is_object(), "expected trace overrides");
        bool addresses = false;
        const Json *nested = nullptr;
        const Json *tracer = nullptr;
        for (auto &[key, value] : config.items()) {
            // Positional maps also accept unprefixed addresses. The
            // account decoder checks their width and hex digits.
            if (key.starts_with("0x") || key.size() == 40) {
                addresses = true;
                continue;
            }
            auto name = option_name(key);
            if (name != "stateoverrides" && name != "blockoverrides" && name != "tracerconfig")
                throw Invalid("unknown field " + Json(key).dump() + " in trace settings");
            auto &field = name == "stateoverrides" ? state : name == "blockoverrides" ? nested : tracer;
            require(!field, "duplicate trace override field");
            field = &value;
        }
        if (addresses) {
            require(!state && !nested && !tracer,
                    "override object mixes account addresses with configuration fields");
            state = &config;
            return;
        }
        if (tracer && !tracer->is_null()) {
            require(tracer->is_object(), "expected tracerConfig object");
            bool seen = false;
            for (auto &[key, value] : tracer->items()) {
                if (option_name(key) != "includeprecompiles")
                    throw Invalid("unknown field " + Json(key).dump() + " in tracerConfig");
                require(!seen, "duplicate includePrecompiles field");
                require(value.is_boolean(), "expected boolean includePrecompiles");
                include_precompiles = value.get<bool>();
                seen = true;
            }
        }
        if (state && state->is_null())
            state = nullptr;
        if (state) {
            require(state->is_object(), "expected account overrides");
            for (auto it = state->begin(); it != state->end(); ++it)
                require(it.key().starts_with("0x") && it.key().size() == 42, "invalid override address");
        }
        if (nested && !nested->is_null()) {
            require(!block, "block overrides given both in the configuration and as a parameter");
            block = nested;
        }
    }
};

ParityOptions trace_options(const Json &types, size_t &vm_budget) {
    require(types.is_array() && types.size() <= 3, "expected at most three trace types");
    ParityOptions opts{vm_budget};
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

Transaction decode_trace_tx(View raw, const Header &h, bool bogota) {
    require(!raw.empty(), "empty transaction");
    if (bogota && raw.front() == 6) {
        const auto info = frame_info(raw, &h);
        const auto limit = uint64_t(h.gas_limit);
        require(info.chain == h.chain_id && (info.gas <= limit || frame_fits_pool_gas(raw, limit)),
                "invalid frame chain or gas limit");
        Transaction tx{};
        tx.sender = info.sender;
        tx.to = info.sender;
        tx.gas_limit = int64_t(info.gas);
        return tx;
    }
    return signed_transaction(raw, h.rev);
}

Json observe_trace(World &world, History &history, const Header &h, const Rules &rules,
                   const Transaction &tx, View raw, const Json *call, const ParityOptions &opts,
                   bool apply, const Hash &id, size_t index, const Json *reference = nullptr,
                   std::span<const TraceFrameUsage> checks = {}) {
    TraceExecution execution{
        .bogota = rules.bogota, .parity = &opts, .reference = reference, .frame_usage = checks};
    CallValidation validation(world, tx.sender);
    if (rules.bogota) {
        if (!raw.empty() && raw.front() == 6)
            execution.frame = raw;
        else if (call)
            execution.call_validation = &validation;
    }
    try {
        return trace_tx(world, h, history, tx, rules.blob, trace_config, apply, nullptr, id, index,
                        execution);
    } catch (const Invalid &error) {
        if (execution.frame.empty())
            throw;
        world.check();
        history.check();
        throw RpcError(-32000, error.what());
    }
}

Json run_trace([[maybe_unused]] Store &store, World &world, History &history, const Header &h,
               const Rules &rules, const Transaction &tx, View raw, const Json *call,
               const ParityOptions &opts, bool apply, const Hash &id = {}, size_t index = 0,
               [[maybe_unused]] const Json *environment = nullptr) {
#ifdef ETHCPP_BOGOTA
    if (rules.bogota) {
        // LEVM reads from a trie root. Materialize only pending private
        // changes so the next transaction sees all nonce, fee and slot edits.
        Json input;
        if (call) {
            input = *call;
            input["gas"] = qty(tx.gas_limit);
        }
        std::vector<TraceFrameUsage> checks;
        auto [tree, changes] = trace_bogota_item(store, history, world.checkpoint(), h, rules.blob, raw,
                                                 std::move(input), environment, &checks);
        // LEVM owns the call result and overlay. The C++ observer reads
        // this exact pre-state before any writes and shares the request's
        // clock and VM response budget. Charge the transaction only once.
        const bool group_frames = opts.trace && !raw.empty() && raw.front() == 6;
        Json observed;
        if (opts.vm_trace || group_frames) {
            auto capture = opts;
            capture.trace = group_frames;
            capture.remaining_gas = nullptr;
            observed = observe_trace(world, history, h, rules, tx, raw, call, capture, false, id, index,
                                     &tree, checks);
        }
        const auto used = u64(tree.at("gasUsed"));
        auto primary = opts;
        primary.trace = opts.trace && !group_frames;
        auto result = parity_result(world, h, id, index, primary, changes, used, std::move(tree));
        if (opts.vm_trace || group_frames) {
            if (observed.at("stateDiff") != result.at("stateDiff"))
                throw RpcError(-32000, "Bogota trace state mismatch");
            if (group_frames)
                result["trace"] = std::move(observed.at("trace"));
            result["vmTrace"] = std::move(observed.at("vmTrace"));
        }
        if (apply)
            world.apply(changes);
        return result;
    }
#endif
    return observe_trace(world, history, h, rules, tx, raw, call, opts, apply, id, index);
}

void replay(Database &db, Block block, const std::optional<Hash> &wanted, const ParityOptions &opts,
            TracePage &out) {
    TraceBudget::check();
    auto &h = block.h;
    const auto rules = db.chain.at(h.timestamp);
    if (!block.txs.empty() && out.count) {
        if (h.number <= db.state_floor)
            throw RpcError(-32000, "parent state unavailable");
        auto history = prepare(db, h, rules);
        auto store = db.state();
        const auto parent_root = db.header(h.parent_hash).state_root;
        World world(store, parent_root);
        size_t start = 0;
        if (wanted)
            while (start < block.txs.size() && transaction_id(block.txs[start]) != *wanted)
                ++start;
        if (start == block.txs.size())
            return;
        if (rules.bogota) {
#ifdef ETHCPP_BOGOTA
            Block prefix;
            prefix.h = h;
            prefix.txs.assign(block.txs.begin(), block.txs.begin() + start);
            replay_bogota_prefix(store, parent_root, world, history, prefix, start, rules.blob);
#else
            replay_native_bogota(world, h, history, rules.blob, std::span{block.txs}.first(start));
#endif
        } else
            replay_prefix(world, h, history, rules.blob, std::span{block.txs}.first(start));
        for (size_t i = start; i < block.txs.size() && out.count; ++i) {
            const auto &raw = block.txs[i];
            auto hash = transaction_id(raw);
            auto tx = decode_trace_tx(raw, h, rules.bogota);
            auto item =
                run_trace(store, world, history, h, rules, tx, raw, nullptr, opts, !wanted, hash, i);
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

void replay(Database &db, Hash id, const std::optional<Hash> &wanted, const ParityOptions &opts,
            TracePage &out) {
    TraceBudget::check();
    if (!db.header(id).number)
        return;
    if (!db.body_available(id))
        throw RpcError(-32000, "block body unavailable");
    replay(db, db.block(id), wanted, opts, out);
}

} // namespace

Json parity_result(World &world, const Header &h, const Hash &id, size_t index,
                   const ParityOptions &opts, const StateDiff &changes, uint64_t gas_used, Json tree) {
    Json result = {{"output", tree.value("output", "0x")},
                   {"trace", Json::array()},
                   {"stateDiff", nullptr},
                   {"vmTrace", nullptr}};
    if (opts.remaining_gas) {
        if (gas_used > *opts.remaining_gas)
            throw RpcError(-32000, "trace calls exceed gas budget");
        *opts.remaining_gas -= gas_used;
    }
    if (id != Hash{} && !opts.located)
        result["transactionHash"] = hex_data(id);
    if (opts.state_diff)
        result["stateDiff"] = state_changes(world, changes);
    if (opts.trace) {
        auto rows = flat_trace(h, id, index, tree,
                               {{"convertParityErrors", true}, {"includePrecompiles", opts.include_precompiles}});
        for (auto &row : rows) {
            if (!row.contains("result"))
                row["result"] = nullptr;
            const auto error = row.value("error", "");
            if (error == "write protection")
                row["error"] = "Mutable Call In Static Context";
            else if (error == "nonce uint64 overflow")
                row["error"] = "Nonce overflow";
            else if (error == "insufficient balance for transfer")
                row["error"] = "Insufficient balance for transfer";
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
    // Charge instruction recording across all calls and replayed transactions.
    // The compact JSON wire size is checked independently by TracePage.
    auto vm_budget = TraceBudget::response_limit();
    const ParityOptions located{.vm_budget = vm_budget, .trace = true, .located = true};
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
        auto opts = replay_all ? trace_options(args.at(1), vm_budget) : located;
        if (args.at(0) == "pending")
            replay(db, pending_block().block, {}, opts, out);
        else
            replay(db, block_id(args.at(0)), {}, opts, out);
    } else if (method == "trace_transaction" || method == "trace_get" ||
               method == "trace_replayTransaction") {
        require(args.size() == (method == "trace_transaction" ? 1 : 2),
                "expected transaction and trace options");
        auto opts =
            method == "trace_replayTransaction" ? trace_options(args.at(1), vm_budget) : located;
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
        require(args.size() >= required && args.size() <= required + (raw ? 1 : 3),
                "expected transaction, trace options and optional block or overrides");
        const CallOverrides overrides(args, required + 1);
        const auto &tag =
            args.size() == required || args.at(required).is_null() ? Json("latest") : args.at(required);
        auto [header, store] = state_at(tag);
        auto rules = db.chain.at(header.timestamp);
        auto history = prepare(db, header, rules);
        World world(store, header.state_root);
        // One private overlay for the entire sequence. Each stateDiff is
        // measured against the preceding call or this initial override.
        std::optional<SimulationHashes> hashes;
        Json environment;
        // Choose the sequence's execution rules before installing any
        // precompile moves. The selected post-state stays the same.
        if (overrides.block) {
            const auto opts = call_block_fields(*overrides.block);
            rules = override_call_block(db, header, history, rules, opts, tag == "pending",
                                        CallOverride::Direct);
            if (header.rev < Revision::PARIS)
                header.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(header.difficulty)});
#ifdef ETHCPP_BOGOTA
            if (rules.bogota && opts.contains("blobBaseFee"))
                environment["blobBaseFee"] = qty(*header.blob_base_fee);
#endif
        }
        if (overrides.state) {
            Json *moves = nullptr;
#ifdef ETHCPP_BOGOTA
            Json dispatch;
            if (rules.bogota)
                moves = &dispatch;
#endif
            override_accounts(world, header.rev, *overrides.state, hashes.emplace(history), moves);
#ifdef ETHCPP_BOGOTA
            if (!dispatch.empty())
                environment["dispatch"] = std::move(dispatch);
#endif
        }
        uint64_t remaining = rpc_gas_budget();
        auto run = [&](const Json &entry) {
            TraceBudget::check();
            auto h = header;
            auto opts = trace_options(entry.at(1), vm_budget);
            opts.include_precompiles = overrides.include_precompiles;
            auto &call = entry.at(0);
            Transaction tx{};
            bytes wire;
            if (raw) {
                wire = data_of(call);
                if (rules.bogota && db.chain.legacy_queues && !wire.empty() && wire.front() == 6)
                    throw RpcError(-32000, "frames require Hegota devnet 1");
                tx = decode_trace_tx(wire, h, rules.bogota);
            } else {
                require(call.is_object(), "expected call object");
                for (auto &[k, v] : call.items())
                    require((rules.bogota && (k == "frames" || k == "maxFee" || k == "nonceKeys")) ||
                                k == "from" || k == "to" || k == "gas" || k == "value" ||
                                k == "input" || k == "data" || k == "nonce" || k == "chainId" ||
                                k == "gasPrice" || k == "maxFeePerGas" || k == "maxPriorityFeePerGas" ||
                                k == "accessList" || k == "type" || k == "maxFeePerBlobGas" ||
                                k == "blobVersionedHashes" || k == "authorizationList",
                            "unsupported call field");
                if (rules.bogota && call.contains("chainId") && u64(call.at("chainId")) != h.chain_id)
                    throw RpcError(-32000, "wrong chain id");
                // The caller and RPC budget cap the total. For frames the
                // block limit applies separately to each grant (EIP-8141).
                auto gas = remaining;
                if (call.contains("gas"))
                    gas = std::min(gas, u64(call.at("gas")));
                if (rules.bogota && (call.contains("frames") || call.contains("maxFee") ||
                                     (call.contains("nonceKeys") && !call.at("nonceKeys").empty()) ||
                                     (call.contains("type") && u64(call.at("type")) == 6))) {
                    if (db.chain.legacy_queues)
                        throw RpcError(-32000, "frames require Hegota devnet 1");
                    wire = frame_envelope(call, h, world, false);
                    tx = decode_trace_tx(wire, h, true);
                    require(uint64_t(tx.gas_limit) <= gas, "frame budgets exceed call gas limit");
                } else {
                    gas = std::min<uint64_t>(gas, h.gas_limit);
                    if (h.rev >= Revision::OSAKA && !rules.bogota)
                        gas = std::min<uint64_t>(gas, MAX_TX_GAS_LIMIT);
                    tx = parse_call(call, h, world, false);
                    if (!tx.max_gas_price && !tx.max_priority_gas_price)
                        h.base_fee = 0;
                    tx.gas_limit = int64_t(gas);
                }
            }
            if (uint64_t(tx.gas_limit) > remaining)
                throw RpcError(-32000, "trace calls exceed gas budget");
            if (many)
                opts.remaining_gas = &remaining;
            return run_trace(store, world, history, h, rules, tx, wire, wire.empty() ? &call : nullptr,
                             opts, many, {}, 0, &environment);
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
