// Drive the same host, transaction transition and tracers used by the node.
// The upstream tests supply isolated pre-state and block context, not a chain.
#include "trace.hpp"
#include <iostream>
namespace eth {
Json replay_trace(const Json &input) {
    const auto &genesis = input.at("genesis");
    auto config = genesis.at("config");
    auto &ctx = input.at("context");
    Chain chain;
    auto time = [&](const char *key) -> std::optional<uint64_t> {
        if (!config.contains(key))
            return {};
        return u64(config.at(key));
    };
    chain.shanghai = time("shanghaiTime");
    chain.cancun = time("cancunTime");
    chain.prague = time("pragueTime");
    chain.osaka = time("osakaTime");
    chain.amsterdam = time("amsterdamTime");
    chain.bpo1 = chain.bpo2 = std::nullopt;
    chain.test_schedule(config);
    Header h;
    h.number = u64(ctx.at("number"));
    h.timestamp = u64(ctx.at("timestamp"));
    h.rev = chain.revision(h.timestamp, h.number);
    h.chain_id = u64(config.at("chainId"));
    h.coinbase = field<Address>(ctx.at("miner"));
    h.gas_limit = u64(ctx.at("gasLimit"));
    h.difficulty = u64(ctx.at("difficulty"));
    if (h.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    else if (genesis.contains("mixHash"))
        h.prev_randao = field<Bytes32>(genesis.at("mixHash"));
    if (h.rev >= Revision::LONDON)
        h.base_fee = u64(ctx.at("baseFeePerGas"));
    auto rules = chain.at(h.timestamp);
    if (h.rev >= Revision::CANCUN) {
        h.excess_blob_gas = 0;
        h.blob_base_fee = compute_blob_gas_price(rules.blob, 0);
    }
    Store store;
    auto root = allocate(store, genesis.at("alloc"));
    World world(store, root);
    History history;
    auto raw = data_of(input.at("input"));
    auto tx = signed_transaction(raw, h.rev);
    auto value = trace_tx(world, h, history, tx, rules.blob, input, false);
    // Both native Go test runners pass new(tracers.Context). The EVM
    // has the given environment but the trace has no containing block.
    if (input.at("tracer") == "flatCallTracer")
        return flat_trace(h, {}, 0, value, input.value("tracerConfig", Json::object()));
    return value;
}
} // namespace eth
int main() {
    std::string line;
    while (std::getline(std::cin, line)) {
        try {
            auto result = eth::replay_trace(eth::Json::parse(line));
            std::cout << eth::Json{{"result", std::move(result)}}.dump() << std::endl;
        } catch (const std::exception &e) {
            std::cout << eth::Json{{"error", e.what()}}.dump() << std::endl;
        }
    }
}
