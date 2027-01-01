#include "node.hpp"
#include <iostream>

namespace eth {
namespace {
// Reconstruct the signed envelope from eth_getBlockByNumber(true). The RPC
// has no debug_getRawBlock. Check each hash before using any transaction.
bytes envelope(const Json &tx) {
    auto type = u64(tx.at("type"));
    if (type == 6) {
        // EIP-8141 reserves an empty nonce-key list. Never silently drop
        // keys advertised by an RPC provider when reconstructing the RLP.
        require(!tx.contains("nonceKeys") || tx.at("nonceKeys") == Json::array(),
                "nonempty or malformed frame nonce keys");
        require(tx.at("frames").is_array(), "invalid frame list");
        bytes frames, blobs;
        for (auto &f : tx.at("frames")) {
            bytes target;
            if (f.contains("target") && !f.at("target").is_null())
                target = rlp::encode(field<Address>(f.at("target")));
            else
                target.push_back(0x80);
            frames += list(rlp::encode(u64(f.at("mode"))) + rlp::encode(u64(f.at("flags"))) + target +
                           rlp::encode_tuple(u64(f.at("executionGas")), u64(f.at("stateGas"))) +
                           rlp::encode(quantity(f.at("value"))) + rlp::encode(data_of(f.at("data"))));
        }
        if (tx.contains("blobVersionedHashes")) {
            require(tx.at("blobVersionedHashes").is_array(), "invalid blob hash list");
            for (auto &hash : tx.at("blobVersionedHashes"))
                blobs += rlp::encode(field<Hash>(hash));
        }
        auto raw =
            list(rlp::encode(u64(tx.at("chainId"))) + list({}) + rlp::encode(u64(tx.at("nonce"))) +
                 rlp::encode(field<Address>(tx.at("from"))) + list(frames) +
                 rlp::encode_tuple(quantity(tx.at("maxFee")), quantity(tx.at("maxPriorityFeePerGas"))) +
                 list(blobs));
        raw.insert(raw.begin(), 6);
        require(transaction_id(raw) == field<Hash>(tx.at("hash")), "frame transaction hash mismatch");
        return raw;
    }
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
        require(tx.at("accessList").is_array(), "invalid transaction access list");
        bytes access;
        for (auto &entry : tx.at("accessList")) {
            require(entry.at("storageKeys").is_array(), "invalid access list storage keys");
            bytes slots;
            for (auto &key : entry.at("storageKeys"))
                slots += rlp::encode(field<Hash>(key));
            auto pair = rlp::encode(field<Address>(entry.at("address")));
            pair += list(slots);
            access += list(pair);
        }
        body += list(access);
    }
    if (type == 3) {
        number("maxFeePerBlobGas");
        require(tx.at("blobVersionedHashes").is_array(), "invalid blob hash list");
        bytes hashes;
        for (auto &hash : tx.at("blobVersionedHashes"))
            hashes += rlp::encode(field<Hash>(hash));
        body += list(hashes);
    }
    if (type == 4) {
        require(tx.at("authorizationList").is_array(), "invalid authorization list");
        bytes auths;
        for (auto &a : tx.at("authorizationList"))
            auths += rlp::encode_tuple(quantity(a.at("chainId")), field<Address>(a.at("address")),
                                       u64(a.at("nonce")), u64(a.at("yParity")), quantity(a.at("r")),
                                       quantity(a.at("s")));
        body += list(auths);
    }
    if (type && tx.contains("yParity") && tx.contains("v"))
        require(quantity(tx.at("yParity")) == quantity(tx.at("v")), "conflicting signature parity");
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
                    u64(tx.at("blockNumber")) == b.h.number &&
                    u64(tx.at("transactionIndex")) == b.txs.size(),
                "wrong transaction position");
        b.txs.push_back(envelope(tx));
    }
    for (auto &w : j.at("withdrawals"))
        b.h.withdrawals.push_back({u64(w.at("index")), u64(w.at("validatorIndex")),
                                   field<Address>(w.at("address")), u64(w.at("amount"))});
    require(b.encoded_size() <= 8388608, "oversized RPC block");
    return b;
}
} // namespace

Header start_public_devnet(Database &db, const Json &spec, std::string_view network) {
    // The Orbit networks share a chain ID. Check the selected genesis before
    // committing a new database, and check it again on every reopen.
    const bool hegota = network == "hegota-devnet-1";
    auto anchor = orbit_genesis;
    if (network == "orb-devnet-2")
        anchor = 0x74e07e53738298628622b93e4fcda6da1652115b66bd4ac71674ad230e3c21bc_bytes32;
    else if (hegota)
        anchor = 0x7dac4ac0870055e4944c45803ed0fedfb860324968dba9300bdc84a7cf2c94a4_bytes32;
    else
        require(network == "orb-devnet-1", "unknown public devnet");
    auto cfg = spec.at("config");
    Chain::normalize_bogota_time(cfg);
    require(u64(cfg.at("chainId")) == (hegota ? 702633016 : 708091751) &&
                u64(cfg.at("bogotaTime")) == (hegota ? 1798564140 : 0),
            "unexpected devnet chain ID or Bogota activation");
    for (auto key : {"shanghaiTime", "cancunTime", "pragueTime", "osakaTime", "bpo1Time",
                     "bpo2Time", "amsterdamTime"})
        require(u64(cfg.at(key)) == 0, "unexpected devnet fork activation");
    return db.start(spec, !hegota, false, Hash{anchor});
}

int orbit_replay(const std::string &genesis, const std::vector<std::string> &paths, unsigned jobs,
                 std::string_view network, const std::vector<std::string> &samples, bool tip_receipts,
                 bool in_memory) {
    // Keep the public JSON comparison independent of peer sync and its database.
    require(!paths.empty(), "missing RPC genesis");
    Database db(in_memory ? ":memory:" : "");
    auto parent = start_public_devnet(db, Json::parse(read_file(genesis)), network);
    const auto anchor = parent.hash;
    uint64_t txs = 0, gas = 0;
    for (size_t i = 0; i < paths.size(); ++i) {
        try {
            const auto json = Json::parse(read_file(paths[i]));
            auto block = rpc_block(json, db.chain);
            auto &h = block.h;
            if (!i) {
                require(h.hash == anchor && block.txs.empty() && h.withdrawals.empty(),
                        "devnet RPC genesis mismatch");
                if (tip_receipts && paths.size() == 1)
                    std::cout << "tip-receipts []\n";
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
                if (tip_receipts && i + 1 == paths.size()) {
                    const auto rows = receipt_list(block, db.receipts(h.hash), db.senders(block));
                    std::cout << "tip-receipts " << rows.dump() << "\n";
                }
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
    std::cerr << network << ": genesis and " << parent.number << " blocks matched, " << txs
              << " transactions, " << gas << " gas\n";
    // Samples can be ahead of the executed prefix. Check the signed envelopes
    // and body commitments without changing the execution head.
    for (const auto &path : samples) {
        const auto b = rpc_block(Json::parse(read_file(path)), db.chain);
        require(b.h.ommers_hash == EmptyListHash && ordered_root(b.txs) == b.h.tx_root &&
                    withdrawal_root(b.h.withdrawals) == b.h.withdrawal_root,
                "sample body commitment mismatch");
        if (!b.h.number)
            require(b.h.hash == anchor, "sample genesis mismatch");
        std::cerr << "checked header and body at " << b.h.number << " " << hex_data(b.h.hash)
                  << "\n";
    }
    return 0;
}
} // namespace eth
