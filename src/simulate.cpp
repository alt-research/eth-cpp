#include "trace.hpp"
#include "orbit_evm.hpp"
#include "interpreter.hpp"
#include <test/state/system_contracts.hpp>
#include <test/state/bal.hpp>
#include <test/state/precompiles.hpp>

namespace eth {
namespace {
using R = Revision;
constexpr uint64_t max_blocks = 256;
constexpr uint64_t rpc_gas_budget = 50000000;
Json log_entries(const TransactionReceipt &receipt, const Header &h, Hash tx, size_t offset) {
    auto logs = Json::array();
    for (auto &l : receipt.logs) {
        auto topics = Json::array();
        for (auto &t : l.topics)
            topics.push_back(hex_data(t));
        logs.push_back({{"address", hex_data(l.addr)},
                        {"topics", std::move(topics)},
                        {"data", hex_data(l.data)},
                        {"blockNumber", qty(h.number)},
                        {"blockTimestamp", qty(uint64_t(h.timestamp))},
                        {"transactionHash", hex_data(tx)},
                        {"transactionIndex", qty(offset)},
                        {"logIndex", qty(logs.size())},
                        {"removed", false}});
    }
    return logs;
}
// A relaxed simulation permits an existing contract as the sender. Preserve
// its actual bytecode and storage in the execution view.
class CallView final : public StateView {
    World &base;
    Address sender;

  public:
    CallView(World &w, Address a) : base(w), sender(a) {}
    std::optional<Account> get_account(const Address &a) const noexcept override {
        auto acc = base.get_account(a);
        if (a == sender && acc)
            acc->code_hash = evmone::state::Account::EMPTY_CODE_HASH;
        return acc;
    }
    bytes get_account_code(const Address &a) const noexcept override {
        return base.get_account_code(a);
    }
    Bytes32 get_storage(const Address &a, const Bytes32 &k) const noexcept override {
        return base.get_storage(a, k);
    }
};
void simulation_error(const std::error_code &error) {
    auto msg = error.message();
    auto code = -32000;
    if (msg.find("FUNDS") != std::string::npos)
        code = -38014;
    else if (msg.find("INTRINSIC") != std::string::npos || msg.find("GAS_TOO_LOW") != std::string::npos)
        code = -38013;
    else if (msg.find("FEE") != std::string::npos)
        code = -38012;
    else if (msg.find("NONCE") != std::string::npos)
        code = -32603;
    throw RpcError(code, msg);
}
} // namespace
Json Node::simulate_blocks(const Json &args) {
    require(args.size() == 2 && args.at(0).is_object(), "expected options and block tag");
    const auto &options = args.at(0);
    const auto &blocks = options.at("blockStateCalls");
    require(blocks.is_array() && !blocks.empty(), "empty block state calls");
    const bool strict = options.value("validation", false);
    const bool full = options.value("returnFullTransactions", false);
    auto id = resolve_tag(args.at(1));
    if (!db.has(id))
        throw RpcError(-32000, "header not found");
    auto parent = db.header(id);
    auto history = db.history(parent);
    auto store = db.state();
    auto &[vm, context] = interpreter();
    uint64_t budget = rpc_gas_budget;
    auto start = uint64_t(parent.number);
    auto number = start, timestamp = uint64_t(parent.timestamp);
    struct Input {
        const Json *item;
        uint64_t time;
    };
    std::vector<Input> chain;
    // Validate ordering, including all gap blocks, before any state access.
    for (const auto &item : blocks) {
        require(item.is_object(), "expected block options");
        auto overrides = item.value("blockOverrides", Json::object());
        require(overrides.is_object(), "bad block overrides");
        auto target = overrides.contains("number") ? u64(overrides.at("number")) : number + 1;
        if (target <= number)
            throw RpcError(-38020, "block numbers must increase");
        if (target - start > max_blocks || target > INT64_MAX)
            throw RpcError(-38026, "too many blocks");
        while (number < target) {
            require(timestamp <= UINT64_MAX - 12, "timestamp overflow");
            auto t = number + 1 == target && overrides.contains("time") ? u64(overrides.at("time"))
                                                                        : timestamp + 12;
            if (t <= timestamp)
                throw RpcError(-38021, "block timestamps must increase");
            ++number;
            chain.push_back({number == target ? &item : nullptr, t});
            timestamp = t;
        }
    }
    auto out = Json::array();
    const Json empty = Json::object();
    size_t bytes_left = 32u << 20;
    for (auto &[input, t] : chain) {
        const auto &row = input ? *input : empty;
        Block block;
        auto &h = block.h;
        h.chain_id = db.chain.id;
        h.number = parent.number + 1;
        h.parent_hash = parent.hash;
        h.parent_timestamp = parent.timestamp;
        h.timestamp = std::bit_cast<int64_t>(t);
        auto rules = db.chain.at(t);
        if (rules.bogota)
            throw RpcError(-32000, "Bogota block simulation unavailable");
        h.rev = db.chain.revision(t, h.number);
        h.gas_limit = parent.gas_limit;
        h.coinbase = parent.coinbase;
        h.difficulty = h.rev < R::PARIS ? parent.difficulty : 0;
        if (h.rev >= R::LONDON && strict)
            h.base_fee = parent.rev < R::LONDON
                             ? 1000000000
                             : calc_base_fee(parent.gas_limit, parent.gas_used, parent.base_fee);
        if (h.rev >= R::CANCUN) {
            auto ex = parent.excess_blob_gas.value_or(0);
            h.excess_blob_gas =
                calc_excess_blob_gas(h.rev, rules.blob, parent.blob_gas_used.value_or(0), ex,
                                     parent.base_fee, compute_blob_gas_price(rules.blob, ex));
            h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
            h.blob_gas_used = 0;
            h.parent_beacon_block_root = Hash{};
        }
        if (h.rev >= R::AMSTERDAM)
            h.slot_number = parent.slot_number.value_or(0) + 1;
        if (row.contains("blockOverrides")) {
            auto overrides = row.at("blockOverrides");
            overrides.erase("time");
            overrides.erase("number");
            if (overrides.contains("beaconRoot")) {
                h.parent_beacon_block_root = field<Hash>(overrides.at("beaconRoot"));
                overrides.erase("beaconRoot");
            }
            if (overrides.contains("withdrawals")) {
                require(h.rev >= R::SHANGHAI && overrides.at("withdrawals").is_array(),
                        "invalid withdrawals");
                for (auto &w : overrides.at("withdrawals"))
                    h.withdrawals.push_back({u64(w.at("index")), u64(w.at("validatorIndex")),
                                             field<Address>(w.at("address")), u64(w.at("amount"))});
                overrides.erase("withdrawals");
            }
            override_block(h, overrides);
            require(uint64_t(h.timestamp) == t && h.number == parent.number + 1,
                    "inconsistent block overrides");
        }
        SimulationHashes hashes(history);
        hashes.base_fee = h.base_fee;
        simulation_map = &hashes;
        struct Reset {
            ~Reset() { simulation_map = nullptr; }
        } reset;
        World scratch(store, parent.state_root);
        if (row.contains("stateOverrides")) {
            auto overrides = row.at("stateOverrides");
            for (auto &[key, opts] : overrides.items()) {
                auto source = fixed<Address>(unhex(key));
                bool precompile = is_precompile(h.rev, source);
                if (opts.contains("movePrecompileToAddress")) {
                    auto to = field<Address>(opts.at("movePrecompileToAddress"));
                    if (!precompile || source == to || overrides.contains(hex_data(to)))
                        throw RpcError(-32000, "invalid precompile override");
                    hashes.overrides[to] = source;
                    opts.erase("movePrecompileToAddress");
                }
                if (precompile)
                    hashes.overrides[source] = {};
            }
            // A pure move changes dispatch without creating a trie account.
            for (auto it = overrides.begin(); it != overrides.end();) {
                if (it->is_object() && it->empty())
                    it = overrides.erase(it);
                else
                    ++it;
            }
            scratch.overrides(overrides);
        }
        auto root = scratch.commit();
        World state(store, root), initial(store, root);
        BalBuilder builder;
        auto apply = [&](size_t index, const StateDiff &diff) {
            history.check();
            state.check();
            if (h.rev >= R::AMSTERDAM) {
                builder.record_diff(uint32_t(index), diff, initial);
                initial.check();
            }
            state.apply(diff);
        };
        apply(0, system_call_block_start(state, h, hashes, h.rev, vm, context));
        auto result = Json::array();
        std::vector<bytes> encoded;
        std::vector<TransactionReceipt> receipts;
        bytes senders;
        size_t log_index = 0;
        int64_t regular = h.gas_limit, state_left = h.gas_limit, cumulative = 0;
        auto calls = row.value("calls", Json::array());
        require(calls.is_array(), "expected calls");
        for (auto &call : calls) {
            require(call.is_object(), "expected call");
            if (!call.contains("blobVersionedHashes"))
                call.erase("maxFeePerBlobGas");
            Header env = h;
            auto tx = parse_call(call, env, state, false);
            if (tx.nonce == UINT64_MAX)
                throw RpcError(-32603, "nonce has max value");
            if (call.contains("nonce") && strict)
                tx.nonce = u64(call.at("nonce"));
            if (call.contains("gasPrice") && tx.type == Transaction::Type::eip1559)
                tx.type = call.contains("accessList") ? Transaction::Type::access_list
                                                      : Transaction::Type::legacy;
            auto remaining = uint64_t(std::max<int64_t>(0, std::min(regular, state_left)));
            auto gas = call.contains("gas") ? u64(call.at("gas")) : remaining;
            if (strict && h.rev == R::OSAKA && !call.contains("gas"))
                gas = std::min<uint64_t>(gas, MAX_TX_GAS_LIMIT);
            if (gas > remaining)
                throw RpcError(-38015, "block gas limit reached");
            tx.gas_limit = std::min(gas, budget);
            if (!strict && !tx.max_gas_price)
                env.base_fee = 0;
            if (tx.max_gas_price < env.base_fee)
                throw RpcError(-38012, "max fee per gas below base fee");
            auto wire = tx;
            if (call.contains("nonce"))
                wire.nonce = u64(call.at("nonce"));
            block.txs.push_back(rlp_encode(wire));
            senders.append(tx.sender.bytes, 20);
            CallView relaxed(state, tx.sender);
            auto &view = strict ? static_cast<StateView &>(state) : static_cast<StateView &>(relaxed);
            auto checked = validate_transaction(view, env, tx, h.rev, regular, state_left,
                                                max_blob_gas_per_block(rules.blob));
            state.check();
            if (auto e = std::get_if<std::error_code>(&checked))
                simulation_error(*e);
            auto props = std::get<TransactionProperties>(checked);
            if (!strict && h.rev >= R::AMSTERDAM) {
                // No regular-gas cap in relaxed RPC execution.
                props.execution_gas_limit += props.state_gas_limit;
                props.state_gas_limit = 0;
            }
            auto receipt = transition(state, env, hashes, tx, h.rev, vm, context, props);
            apply(block.txs.size(), receipt.state_diff);
            budget -= uint64_t(receipt.gas_used);
            regular -= receipt.block_gas_used - receipt.state_gas_used;
            state_left -= receipt.state_gas_used;
            if (h.blob_gas_used)
                *h.blob_gas_used += tx.blob_gas_used();
            cumulative += receipt.gas_used;
            receipt.cumulative_gas_used = cumulative;
            const bool ok = receipt.status == EVMC_SUCCESS;
            Json entry = {{"gasUsed", qty(receipt.gas_used)},
                          {"maxUsedGas", qty(hashes.peak)},
                          {"status", ok ? "0x1" : "0x0"},
                          {"returnData", ok ? hex_data(receipt.output) : "0x"},
                          {"logs", log_entries(receipt, h, digest(block.txs.back()), receipts.size())}};
            for (auto &log : entry["logs"])
                log["logIndex"] = qty(log_index++);
            if (ok && !tx.to) {
                auto hash = digest(rlp::encode_tuple(tx.sender, tx.nonce));
                auto contract = fixed<Address>({hash.bytes + 12, 20});
                for (auto &m : receipt.state_diff.modified_accounts)
                    if (m.addr == contract && m.code)
                        entry["returnData"] = hex_data(*m.code);
            }
            if (!ok) {
                if (receipt.status == EVMC_REVERT)
                    entry["error"] = {{"code", 3},
                                      {"message", revert_reason(receipt.output)},
                                      {"data", hex_data(receipt.output)}};
                else
                    entry["error"] = {{"code", -32015},
                                      {"message", evmc_status_code_to_string(receipt.status)}};
            }
            result.push_back(std::move(entry));
            receipt.output = {};
            receipt.state_diff = {};
            if (h.rev < R::BYZANTIUM)
                receipt.post_state = state.commit();
            encoded.push_back(rlp_encode(receipt));
            receipts.push_back(std::move(receipt));
        }
        auto end = receipts.size() + 1;
        std::optional<uint64_t> reward;
        if (h.rev < R::PARIS)
            reward = (h.rev < R::BYZANTIUM    ? 5
                      : h.rev < R::PETERSBURG ? 3
                                              : 2) *
                     1000000000000000000ULL;
        apply(end, finalize(state, h.rev, h.coinbase, reward, h.ommers, h.withdrawals));
        if (h.rev >= R::PRAGUE) {
            auto deposits = collect_deposit_requests(receipts);
            require(deposits.has_value(), "invalid deposits");
            std::vector<Requests> requests;
            requests.push_back(std::move(*deposits));
            auto system = system_call_block_end(state, h, hashes, h.rev, vm, context);
            if (auto error = std::get_if<std::error_code>(&system))
                throw RpcError(-32000, error->message());
            auto &after = std::get<RequestsResult>(system);
            apply(end, after.state_diff);
            for (auto &req : after.requests)
                requests.push_back(std::move(req));
            h.requests = calculate_requests_hash(requests);
        }
        if (h.rev >= R::AMSTERDAM)
            h.bal = digest(builder.build().rlp_encode());
        h.tx_root = ordered_root(block.txs);
        h.receipt_root = ordered_root(encoded);
        h.bloom = compute_bloom_filter(receipts);
        h.state_root = state.commit();
        h.gas_used = h.gas_limit - std::min(regular, state_left);
        h.withdrawal_root = withdrawal_root(h.withdrawals);
        h.hash = digest(h.encode());
        Json response = h.json();
        response["uncles"] = Json::array();
        response["size"] = qty(block.encode().size());
        if (h.rev >= R::SHANGHAI) {
            auto values = Json::array();
            for (auto &w : h.withdrawals)
                values.push_back({{"address", hex_data(w.recipient)},
                                  {"index", qty(w.index)},
                                  {"validatorIndex", qty(w.validator_index)},
                                  {"amount", qty(w.amount_in_gwei)}});
            response["withdrawals"] = std::move(values);
        }
        auto transactions = Json::array();
        for (size_t i = 0; i < block.txs.size(); i++) {
            auto &raw = block.txs[i];
            transactions.push_back(full ? tx_json(raw, &h, i, senders) : Json(hex_data(digest(raw))));
            for (auto &log : result.at(i).at("logs"))
                log["blockHash"] = hex_data(h.hash);
        }
        response["transactions"] = std::move(transactions);
        response["calls"] = std::move(result);
        auto size = response.dump().size();
        if (size > bytes_left)
            throw RpcError(-32000, "simulation exceeds response limit");
        bytes_left -= size;
        out.push_back(std::move(response));
        history.hashes[h.number] = h.hash;
        parent = h;
    }
    return out;
}
} // namespace eth
