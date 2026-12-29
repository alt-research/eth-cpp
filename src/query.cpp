#include "node.hpp"
#include "bogota.hpp"
#include "interpreter.hpp"
namespace eth {
namespace {
Json nodes(const std::vector<bytes> &path) {
    auto out = Json::array();
    for (auto &raw : path)
        out.push_back(hex_data(raw));
    return out;
}
} // namespace
// Re-execute from the parent, including final trie normalization. The read
// set then contains both execution paths and siblings needed for branch collapse.
Json Node::witness(const Hash &hash) {
    auto block = db.block(hash);
    require(block.h.number > 0, "genesis has no execution witness");
    auto parent = db.header(block.h.parent_hash);
    auto history = db.history(parent);
    std::unordered_set<Hash> programs;
    auto store = db.state();
    store.code_reads = &programs;
    execute(store, history, parent, block, db.chain, jobs);
    auto headers = Json::array(), codes = Json::array(), state = Json::array();
    for (auto n = parent.number - int64_t(history.hashes.size()) + 1; n <= parent.number; ++n)
        headers.push_back(db.header(history.hashes.at(n)).json());
    for (auto &[key, value] : store.known)
        (programs.contains(key) ? codes : state).push_back(hex_data(value));
    return {{"headers", std::move(headers)}, {"codes", std::move(codes)}, {"state", std::move(state)}};
}
Json Node::proof(const Json &args) {
    require(args.size() == 3 && args.at(1).is_array() && args.at(1).size() <= 1024,
            "expected address, slots and block");
    auto address = field<Address>(args.at(0));
    auto hash = resolve_tag(args.at(2));
    if (!db.has(hash))
        throw RpcError(-32001, "Unknown block");
    auto store = db.state();
    std::vector<bytes> path;
    auto account = read_account(store, db.header(hash).state_root, address, &path).value_or(Record{});
    Json response = {{"address", hex_data(address)},
                     {"balance", qty(account.info.balance)},
                     {"nonce", qty(account.info.nonce)},
                     {"storageHash", hex_data(account.storage)},
                     {"codeHash", hex_data(account.info.code_hash)},
                     {"accountProof", nodes(path)},
                     {"storageProof", Json::array()}};
    for (auto &slot : args.at(1)) {
        path.clear();
        auto key = intx::be::store<Bytes32>(quantity(slot));
        auto value = read_slot(store, account.storage, key, &path);
        response["storageProof"].push_back({{"key", hex_data(key)},
                                            {"value", qty(intx::be::load<uint256>(value))},
                                            {"proof", nodes(path)}});
    }
    return response;
}
Json Node::simulate(const Json &args, bool estimate) {
    require(!args.empty() && args.size() <= 2 && args.at(0).is_object(),
            "expected call and optional block");
    const auto &call = args.at(0);
    auto hash = resolve_tag(args.size() == 2 ? args.at(1) : Json("latest"));
    if (!db.has(hash))
        throw RpcError(-32001, "Unknown block");
    auto h = db.header(hash);
    const auto rules = db.chain.at(h.timestamp);
    for (auto &[k, v] : call.items()) {
#ifdef ETHCPP_BOGOTA
        if (rules.bogota &&
            (k == "frames" || k == "maxFee" || k == "type" || k == "nonceKeys" ||
             k == "authorizationList" || k == "blobVersionedHashes" || k == "maxFeePerBlobGas"))
            continue;
#endif
        require(k == "from" || k == "to" || k == "gas" || k == "value" || k == "input" || k == "data" ||
                    k == "nonce" || k == "chainId" || k == "gasPrice" || k == "maxFeePerGas" ||
                    k == "maxPriorityFeePerGas" || k == "accessList",
                "unsupported call field");
    }
    if (h.excess_blob_gas)
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    History history;
    if (h.number) {
        auto parent = db.header(h.parent_hash);
        h.parent_timestamp = parent.timestamp;
        history = db.history(parent);
    }
    auto store = db.state();
    World state(store, h.state_root);
    Transaction tx{};
    tx.type = Transaction::Type::eip1559;
    tx.chain_id = call.contains("chainId") ? u64(call.at("chainId")) : db.chain.id;
    if (call.contains("from"))
        tx.sender = field<Address>(call.at("from"));
    if (call.contains("to") && !call.at("to").is_null())
        tx.to = field<Address>(call.at("to"));
    auto account = state.get_account(tx.sender);
    state.check();
    tx.nonce = call.contains("nonce") ? u64(call.at("nonce")) : (account ? account->nonce : 0);
    if (call.contains("value"))
        tx.value = quantity(call.at("value"));
    if (call.contains("input"))
        tx.data = data_of(call.at("input"));
    if (call.contains("data")) {
        auto input = data_of(call.at("data"));
        require(!call.contains("input") || tx.data == input, "conflicting data and input");
        tx.data = std::move(input);
    }
    if (call.contains("accessList")) {
        require(call.at("accessList").is_array(), "bad access list");
        for (auto &item : call.at("accessList")) {
            auto &entry = tx.access_list.emplace_back();
            entry.first = field<Address>(item.at("address"));
            require(item.at("storageKeys").is_array(), "bad storage keys");
            for (auto &slot : item.at("storageKeys"))
                entry.second.push_back(field<Bytes32>(slot));
        }
    }
    if (call.contains("gasPrice")) {
        require(!call.contains("maxFeePerGas") && !call.contains("maxPriorityFeePerGas"),
                "ambiguous gas price");
        tx.max_gas_price = tx.max_priority_gas_price = quantity(call.at("gasPrice"));
    } else {
        if (call.contains("maxFeePerGas"))
            tx.max_gas_price = quantity(call.at("maxFeePerGas"));
        if (call.contains("maxPriorityFeePerGas"))
            tx.max_priority_gas_price = quantity(call.at("maxPriorityFeePerGas"));
    }
    // A zero-price simulation does not debit the sender for gas.
    if (!rules.bogota && !tx.max_gas_price && !tx.max_priority_gas_price)
        h.base_fee = 0;
    uint64_t limit = std::min<uint64_t>(h.gas_limit, 50000000);
    if (h.rev == Revision::OSAKA)
        limit = std::min<uint64_t>(limit, MAX_TX_GAS_LIMIT);
    if (call.contains("gas"))
        limit = std::min(limit, u64(call.at("gas")));
    if (estimate && tx.max_gas_price != 0 && account && account->balance >= tx.value) {
        auto affordable = (account->balance - tx.value) / tx.max_gas_price;
        if (affordable < limit)
            limit = uint64_t(affordable);
    }
    auto &[vm, context] = interpreter();
    // Every trial starts at the identical root. Never apply the resulting diff.
    auto trial = [&](int64_t gas, bool mandatory) -> std::optional<bytes> {
#ifdef ETHCPP_BOGOTA
        if (rules.bogota) {
            Json input = call;
            input["gas"] = qty(gas);
            if (!input.contains("to"))
                input["to"] = nullptr;
            if (input.contains("input"))
                input.erase("data");
            return simulate_bogota(store, history, h, rules.blob, input, estimate, mandatory);
        }
#endif
        tx.gas_limit = gas;
        auto check = validate_transaction(state, h, tx, h.rev, h.gas_limit, h.gas_limit, 0);
        state.check();
        if (auto e = std::get_if<std::error_code>(&check)) {
            if (mandatory)
                throw RpcError(-32000, e->message());
            return {};
        }
        auto result = transition(state, h, history, tx, h.rev, vm, context,
                                 std::get<TransactionProperties>(check));
        state.check();
        history.check();
        if (result.status == EVMC_SUCCESS)
            return bytes{result.output};
        if (!mandatory)
            return {};
        if (result.status == EVMC_REVERT)
            throw RpcError(3, "execution reverted", hex_data(result.output));
        throw RpcError(-32000, evmc_status_code_to_string(result.status));
    };
    auto result = trial(limit, true);
    if (!estimate)
        return hex_data(*result);
    int64_t lo = h.rev >= Revision::AMSTERDAM ? 11999 : 20999, hi = limit;
    while (hi - lo > 1) {
        auto mid = lo + (hi - lo) / 2;
        if (trial(mid, false))
            hi = mid;
        else
            lo = mid;
    }
    return qty(hi);
}
} // namespace eth
