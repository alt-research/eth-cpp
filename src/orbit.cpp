#include "node.hpp"
#include <iostream>

namespace eth {
namespace {
// Reconstruct the signed envelope from eth_getBlockByNumber(true). The RPC
// has no debug_getRawBlock. Check each hash before using any transaction.
bytes envelope(const Json &tx) {
    auto type = u64(tx.at("type"));
    if (type > 4)
        throw Missing("unsupported Orbit transaction type " + qty(type));
    bytes body;
    auto number = [&](const char *key) { body += rlp::encode(quantity(tx.at(key))); };
    if (type)
        number("chainId");
    number("nonce");
    if (type >= 2) {
        number("maxPriorityFeePerGas");
        number("maxFeePerGas");
    } else
        number("gasPrice");
    number("gas");
    if (tx.at("to").is_null())
        body.push_back(0x80);
    else
        body += rlp::encode(field<Address>(tx.at("to")));
    number("value");
    body += rlp::encode(data_of(tx.at("input")));
    if (type) {
        bytes access;
        for (auto &entry : tx.at("accessList")) {
            bytes slots;
            for (auto &key : entry.at("storageKeys"))
                slots += rlp::encode(field<Hash>(key));
            access += list(rlp::encode(field<Address>(entry.at("address"))) + list(slots));
        }
        body += list(access);
    }
    if (type == 3) {
        number("maxFeePerBlobGas");
        bytes hashes;
        for (auto &hash : tx.at("blobVersionedHashes"))
            hashes += rlp::encode(field<Hash>(hash));
        body += list(hashes);
    }
    if (type == 4) {
        bytes auths;
        for (auto &a : tx.at("authorizationList"))
            auths += rlp::encode_tuple(quantity(a.at("chainId")), field<Address>(a.at("address")),
                                       u64(a.at("nonce")), u64(a.at("yParity")), quantity(a.at("r")),
                                       quantity(a.at("s")));
        body += list(auths);
    }
    number(type && tx.contains("yParity") ? "yParity" : "v");
    number("r");
    number("s");
    auto raw = list(body);
    if (type)
        raw.insert(raw.begin(), uint8_t(type));
    require(digest(raw) == field<Hash>(tx.at("hash")), "signed transaction hash mismatch");
    return raw;
}
Block rpc_block(const Json &j, const Chain &chain) {
    Block b;
    require(j.contains("hash"), "missing RPC header hash");
    b.h = Header::from_json(j, chain);
    require(j.at("transactions").is_array() && j.at("withdrawals").is_array() &&
                j.at("uncles") == Json::array(),
            "bad RPC block body");
    for (auto &tx : j.at("transactions")) {
        require(field<Hash>(tx.at("blockHash")) == b.h.hash &&
                    u64(tx.at("transactionIndex")) == b.txs.size(),
                "wrong transaction position");
        b.txs.push_back(envelope(tx));
    }
    for (auto &w : j.at("withdrawals"))
        b.h.withdrawals.push_back({u64(w.at("index")), u64(w.at("validatorIndex")),
                                   field<Address>(w.at("address")), u64(w.at("amount"))});
    require(b.encode().size() <= 8388608, "oversized RPC block");
    return b;
}
} // namespace

int orbit_replay(const std::string &genesis, const std::vector<std::string> &paths, unsigned jobs) {
    // Test-only commitment comparison. Never start an Engine server with this
    // partial development fork or persist the result in a node's database.
    Database db("");
    auto parent = db.start(Json::parse(read_file(genesis)), true);
    constexpr auto anchor = 0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6_bytes32;
    require(parent.hash == anchor, "orb-devnet-1 genesis allocation mismatch");
    uint64_t txs = 0, gas = 0;
    for (size_t i = 0; i < paths.size(); ++i) {
        try {
            const auto json = Json::parse(read_file(paths[i]));
            auto block = rpc_block(json, db.chain);
            auto &h = block.h;
            if (!i) {
                require(h.hash == anchor && block.txs.empty() && h.withdrawals.empty(),
                        "orb-devnet-1 RPC genesis mismatch");
            } else {
                auto history = db.history(parent);
                auto state = db.state();
                auto result = execute(state, history, parent, block, db.chain, jobs);
                for (size_t n = 0; n < block.txs.size(); ++n)
                    require(fixed<Address>(View{result.senders}.substr(n * 20, 20)) ==
                                field<Address>(json.at("transactions").at(n).at("from")),
                            "recovered sender mismatch");
                db.save(block, result, state);
                parent = h;
            }
            std::cout << h.number << " " << hex_data(h.hash) << " matched, " << block.txs.size()
                      << " transactions, " << h.gas_used << " gas\n";
            gas += h.gas_used;
            txs += block.txs.size();
        } catch (const std::exception &e) {
            std::cerr << paths[i] << " stopped at height " << i << ": " << e.what() << "\n";
            return 1;
        }
    }
    std::cerr << "orb-devnet-1: genesis and " << parent.number << " blocks matched, " << txs
              << " transactions, " << gas << " gas (experimental, partial Bogota rules)\n";
    return 0;
}
} // namespace eth
