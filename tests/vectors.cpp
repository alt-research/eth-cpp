// Execute external opcode/precompile vectors with the client's own VM and host.
#include "block.hpp"
#include "interpreter.hpp"
#include <test/state/host.hpp>
#include <test/state/precompiles.hpp>
#include <iostream>

namespace eth {
namespace {
Revision fork(const std::string &name) {
    static const std::map<std::string, Revision> revisions{
        {"byzantium", Revision::BYZANTIUM}, {"istanbul", Revision::ISTANBUL},
        {"berlin", Revision::BERLIN},       {"cancun", Revision::CANCUN},
        {"prague", Revision::PRAGUE},       {"osaka", Revision::OSAKA}};
    return revisions.at(name);
}
Json decode_value(View &input, unsigned depth = 0) {
    require(depth < 256, "deep RLP");
    auto value = take(input);
    if (!value.is_list)
        return hex_data(value.payload);
    auto items = Json::array();
    while (!value.payload.empty())
        items.push_back(decode_value(value.payload, depth + 1));
    return items;
}
bytes encode_value(const Json &value) {
    if (value.is_string())
        return rlp::encode(data_of(value));
    bytes body;
    for (auto &child : value)
        body += encode_value(child);
    return list(body);
}
void check(const Json &test) {
    if (test.contains("rlp")) {
        auto raw = data_of(test.at("rlp"));
        View data = raw;
        Json decoded;
        try {
            decoded = decode_value(data);
            require(data.empty(), "trailing RLP");
        } catch (const Invalid &) {
            if (test.value("invalid", false))
                return;
            throw;
        }
        require(!test.value("invalid", false), "accepted invalid RLP");
        if (test.contains("value"))
            require(decoded == test.at("value"), "wrong decoded value");
        require(encode_value(decoded) == raw, "noncanonical encoding");
        return;
    }
    if (test.contains("trie")) {
        Store store;
        auto root = EMPTY_MPT_HASH;
        for (auto &entry : test.at("trie")) {
            auto path = path_of(digest(data_of(entry.at(0))));
            auto value = data_of(entry.at(1));
            std::vector<Edit> changes{{path, value}};
            root = update(store, root, changes);
            require(lookup(store, root, path) == value, "lookup");
        }
        require(root == field<Hash>(test.at("root")), "secure trie root");
        return;
    }
    if (test.contains("chain")) {
        Chain c;
        c.fixed_rules = Rules{Revision::CANCUN, {3, 6, 3338477}};
        auto raw = data_of(test.at("chain"));
        View data = raw;
        size_t count = 0;
        Hash prior{};
        while (!data.empty()) {
            auto item = take(data);
            auto b = Block::decode(item.raw, c);
            require(b.encode() == item.raw, "block round-trip");
            require(b.h.number == int64_t(++count) && (count == 1 || prior == b.h.parent_hash),
                    "disconnected chain");
            prior = b.h.hash;
            const auto key = std::to_string(count);
            if (test.at("hashes").contains(key))
                require(prior == field<Hash>(test.at("hashes").at(key)), "block hash");
        }
        require(count == test.at("count"), "block count");
        return;
    }
    auto input = data_of(test.at("input"));
    auto rev = fork(str(test.at("fork")));
    Store store;
    World world(store, EMPTY_MPT_HASH);
    Header header;
    header.rev = rev;
    header.chain_id = 1;
    History history;
    Transaction tx{};
    State state(world);
    auto &[vm, ctx] = interpreter();
    Host host{rev, vm, ctx, state, header, history, tx};
    evmc_message msg{};
    msg.kind = EVMC_CALL;
    msg.gas = 100000000;
    auto target = u64(test.at("address"));
    msg.code_address.bytes[19] = uint8_t(target);
    msg.code_address.bytes[18] = uint8_t(target >> 8);
    msg.recipient = msg.code_address;
    if (target) {
        require(is_precompile(rev, fixed<Address>({msg.code_address.bytes, 20})),
                "inactive precompile");
        msg.input_data = input.data();
        msg.input_size = input.size();
    }
    auto result = target ? host.call(msg) : evmone::execute(vm, ctx, host, rev, msg, input);
    if (test.at("output").is_null()) {
        // Malformed lengths use GasCostMax in evmone, while malformed
        // points fail in the execution stage. Both must consume all gas.
        require(
            (result.status_code == EVMC_PRECOMPILE_FAILURE || result.status_code == EVMC_OUT_OF_GAS) &&
                result.gas_left == 0 && result.output_size == 0,
            "expected exceptional halt and no output");
        return;
    }
    require(result.status_code == EVMC_SUCCESS, "execution failed");
    require(View{result.output_data, result.output_size} == data_of(test.at("output")), "output");
    if (test.contains("gas") && u64(test.at("gas")) != uint64_t(msg.gas - result.gas_left))
        throw Invalid("gas " + std::to_string(msg.gas - result.gas_left) + " expected " +
                      test.at("gas").dump());
}
} // namespace
} // namespace eth

int main() {
    std::string line;
    size_t failures = 0;
    while (std::getline(std::cin, line)) {
        auto test = eth::Json::parse(line);
        try {
            eth::check(test);
        } catch (const std::exception &e) {
            ++failures;
            std::cout << test.at("id").get<std::string>() << " " << e.what() << "\n";
        }
    }
    return failures ? 1 : 0;
}
