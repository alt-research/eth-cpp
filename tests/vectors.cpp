// Execute external opcode/precompile vectors with the client's own VM and host.
#include "block.hpp"
#include "interpreter.hpp"
#include <test/state/host.hpp>
#include <test/state/precompiles.hpp>
#include <iostream>
#include <iterator>
#include <map>
#include <set>

namespace eth {
namespace {
Revision fork(const std::string &name) {
    static const std::map<std::string, Revision> revisions{
        {"frontier", Revision::FRONTIER}, {"byzantium", Revision::BYZANTIUM},
        {"istanbul", Revision::ISTANBUL}, {"berlin", Revision::BERLIN},
        {"cancun", Revision::CANCUN},     {"prague", Revision::PRAGUE},
        {"osaka", Revision::OSAKA},       {"amsterdam", Revision::AMSTERDAM}};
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

void check_neighbors(Store &store, const Hash &root, View path, const std::optional<bytes> &previous,
                     const std::optional<bytes> &next) {
    require(previous_raw(store, root, path) == previous, "raw previous");
    require(next_raw(store, root, path) == next, "raw next");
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
    if (test.contains("probe")) {
        // The Ethereum ordering fixture supplies keys but no values or root.
        Store store;
        std::vector<Edit> entries;
        for (const auto &key : test.at("keys"))
            entries.push_back({nibbles(data_of(key)), bytes{1}});
        auto root = update_raw(store, EMPTY_MPT_HASH, entries);
        auto expected = [](const Json &key) -> std::optional<bytes> {
            if (key.is_null())
                return std::nullopt;
            return nibbles(data_of(key)); // "0x" is an engaged optional.
        };
        check_neighbors(store, root, nibbles(data_of(test.at("probe"))), expected(test.at("previous")),
                        expected(test.at("next")));
        return;
    }
    if (test.contains("trie")) {
        Store store;
        auto root = EMPTY_MPT_HASH;
        if (!test.value("secure", true)) {
            std::set<bytes> touched;
            std::map<bytes, bytes> latest;
            auto neighbors = [&](const bytes &path) {
                // Strict order on live keys only, including when the probe is
                // absent or is itself the empty key.
                std::optional<bytes> previous, next;
                if (auto it = latest.lower_bound(path); it != latest.begin())
                    previous = std::prev(it)->first;
                if (auto it = latest.upper_bound(path); it != latest.end())
                    next = it->first;
                check_neighbors(store, root, path, previous, next);
            };
            for (const auto &entry : test.at("trie")) {
                auto path = nibbles(data_of(entry.at(0)));
                auto value = data_of(entry.at(1));
                std::vector<Edit> changes{{path, value}};
                root = update_raw(store, root, changes);
                require(lookup_raw(store, root, path) == value, "raw lookup");
                touched.insert(path);
                if (value.empty())
                    latest.erase(path);
                else
                    latest.insert_or_assign(path, std::move(value));
                neighbors(path);
            }
            require(root == field<Hash>(test.at("root")), "raw trie root");
            neighbors({});
            neighbors(bytes{0, 0});
            neighbors(bytes(64, 15));
            // Recheck all keys after later edits, including deletions and
            // overwritten branch values. Build the same final map in one batch.
            std::vector<Edit> batch;
            for (const auto &path : touched) {
                neighbors(path);
                auto it = latest.find(path);
                auto value = it == latest.end() ? View{} : View{it->second};
                std::vector<bytes> proof;
                require(lookup_raw(store, root, path, &proof) == value, "final raw lookup");
                Store witness;
                for (auto &node : proof)
                    witness.save(std::move(node));
                require(lookup_raw(witness, root, path) == value, "raw proof lookup");
                if (it != latest.end())
                    batch.push_back({path, it->second});
            }
            Store fresh;
            require(update_raw(fresh, EMPTY_MPT_HASH, batch) == root, "raw batch root");
            return;
        }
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
    if (test.contains("dump")) {
        Store store;
        for (auto &entry : test.at("dump"))
            require(store.save(data_of(entry.at("val"))) == field<Hash>(entry.at("key")), "node hash");
        for (auto &entry : test.at("accounts")) {
            auto key = nibbles(data_of(entry.at("key")));
            auto encoded = lookup(store, field<Hash>(test.at("root")), key);
            auto fields = single_list(encoded);
            auto nonce = take(fields);
            auto balance = take(fields);
            auto storage = take(fields);
            auto code = take(fields);
            require(nonce.payload.empty() && balance.payload == data_of(entry.at("balance")) &&
                        storage.payload.empty() && fixed<Hash>(code.payload) == digest(View{}) &&
                        fields.empty(),
                    "legacy trie account");
        }
        return;
    }
    if (test.contains("header")) {
        Chain c;
        c.fixed_rules = Rules{Revision::BYZANTIUM, {0, 0, 1}};
        auto raw = data_of(test.at("header"));
        auto header = Header::decode(raw, c);
        require(header.encode() == raw && header.number == test.at("number"), "header round-trip");
        return;
    }
    if (test.contains("chain")) {
        Chain c;
        c.fixed_rules = Rules{fork(test.value("fork", "cancun")), {3, 6, 3338477}};
        auto raw = data_of(test.at("chain"));
        View data = raw;
        size_t count = 0;
        Hash prior{};
        while (!data.empty()) {
            auto item = take(data);
            auto b = Block::decode(item.raw, c);
            require(b.encode() == item.raw, "block round-trip");
            auto number = test.value("first", int64_t(1)) + int64_t(count++);
            require(b.h.number == number && (count == 1 || prior == b.h.parent_hash),
                    "disconnected chain");
            require(ordered_root(b.txs) == b.h.tx_root, "transaction trie");
            if (test.contains("transactions"))
                require(b.txs.size() == test.at("transactions"), "transaction count");
            prior = b.h.hash;
            const auto key = std::to_string(number);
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
    if (test.contains("gas_limit")) {
        // Keep Ethrex's ample allowance below evmone's GasCostMax sentinel.
        const auto limit = u64(test.at("gas_limit"));
        require(target != 0 && limit <= (uint64_t{1} << 62), "invalid precompile gas limit");
        msg.gas = static_cast<int64_t>(limit);
    }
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
        if (test.value("exceeds_gas", false))
            require(result.status_code == EVMC_OUT_OF_GAS, "expected out of gas");
        if (test.value("precompile_failure", false))
            require(result.status_code == EVMC_PRECOMPILE_FAILURE, "expected precompile failure");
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
