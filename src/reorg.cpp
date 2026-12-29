#include "node.hpp"

namespace eth {
Node::Node(const Json &test) : db(":memory:"), jobs(1), legacy_engine(true) {
    db.chain = Chain::fixture(test);
    Block genesis;
    genesis.h = Header::from_json(test.at("genesisBlockHeader"), db.chain);
    Store store;
    require(allocate(store, test.at("pre")) == genesis.h.state_root, "genesis root");
    db.save(genesis, {}, store);
}
namespace {
// Drive the same RPC dispatcher as the HTTP server. Follow only the branch
// matching the observed result, including error codes and forkchoice effects.
class Scenario {
    Node node;
    Json blocks, genesis, attributes, payload_id;
    Json rpc(const std::string &method, Json::initializer_list_t args) {
        return node.request(method, Json::array(args));
    }
    Json hash(const Json &name) const {
        if (name.is_null() || name == "null")
            return nullptr;
        if (name == "zero")
            return hex_data(Hash{});
        if (name == "genesis")
            return genesis;
        return blocks.at(str(name)).at("params").at(0).at("blockHash");
    }
    Json raw(const Json &ref) const {
        return blocks.at(str(ref.at("block")))
            .at("params")
            .at(0)
            .at("transactions")
            .at(u64(ref.at("index")));
    }
    Json canonical(const Json &name) {
        auto b = rpc("eth_getBlockByNumber", {name, false});
        return b.is_null() ? Json(nullptr) : b.at("hash");
    }
    void check_block(const Json &tag, const Json &wanted) {
        auto got = canonical(tag);
        if (got != hash(wanted) && !(got.is_null() && wanted == "zero"))
            throw Invalid("block " + tag.dump() + " expected " + wanted.dump() + ", got " + got.dump());
    }
    bool matches(const Json &expected, const Json &result, int error, bool moved) {
        if (expected.contains("errorCode"))
            return str(expected.at("errorCode")) == std::to_string(error);
        if (error)
            return false;
        const auto &status = result.contains("payloadStatus") ? result.at("payloadStatus") : result;
        if (status.at("status") != expected.at("status"))
            return false;
        if (expected.contains("latestValidHash") &&
            status.at("latestValidHash") != hash(expected.at("latestValidHash")))
            return false;
        if (expected.value("validationError", "") == "required" &&
            (!status.at("validationError").is_string() || str(status.at("validationError")).empty()))
            return false;
        if (expected.contains("headMoved") && expected.at("headMoved") != moved)
            return false;
        if (expected.contains("payloadId") &&
            ((expected.at("payloadId") == "null") != result.at("payloadId").is_null()))
            return false;
        return true;
    }
    void engine(const Json &step) {
        const bool fcu = step.at("type") == "forkchoiceUpdated";
        auto before = fcu ? canonical("latest") : Json(nullptr);
        Json response;
        int error = 0;
        try {
            if (fcu) {
                Json fork = {{"headBlockHash", hash(step.at("head"))},
                             {"safeBlockHash", hash(step.at("safe"))},
                             {"finalizedBlockHash", hash(step.at("finalized"))}};
                attributes = step.value("payloadAttributes", Json(nullptr));
                response =
                    rpc("engine_forkchoiceUpdatedV" + str(step.at("version")), {fork, attributes});
                payload_id = response.at("payloadId");
            } else {
                const auto &b = blocks.at(str(step.at("block")));
                response =
                    node.request("engine_newPayloadV" + str(b.at("newPayloadVersion")), b.at("params"));
            }
        } catch (const RpcError &e) {
            error = e.code;
            response = e.what();
        }
        auto moved = fcu && before != canonical("latest");
        for (auto &expected : step.at("expect")) {
            if (!matches(expected, response, error, moved))
                continue;
            auto &name = str(expected.at("id"));
            if (step.at("branches").contains(name))
                run(step.at("branches").at(name));
            return;
        }
        throw Invalid("unexpected " + str(step.at("type")) + " " +
                      str(step.at(fcu ? "head" : "block")) + " " + std::to_string(error) + " " +
                      response.dump());
    }
    void proposal(const Json &step) {
        auto result = rpc("engine_getPayloadV" + str(step.at("version")), {payload_id});
        const auto &p = result.contains("executionPayload") ? result.at("executionPayload") : result;
        const auto &parent = step.at("parent");
        require(p.at("parentHash") == hash(parent), "proposal parent");
        auto &txs = p.at("transactions");
        for (auto key : {"transactionsInclude", "transactionsExclude"}) {
            for (auto &ref : step.at(key)) {
                bool found = std::find(txs.begin(), txs.end(), raw(ref)) != txs.end();
                require(found == (std::string_view(key) == "transactionsInclude"), key);
            }
        }
        auto args = Json::array({p});
        if (attributes.contains("parentBeaconBlockRoot")) {
            args.push_back(Json::array());
            args.push_back(attributes.at("parentBeaconBlockRoot"));
        }
        if (result.contains("executionRequests"))
            args.push_back(result.at("executionRequests"));
        blocks[str(step.at("bind"))] = {
            {"params", args}, {"newPayloadVersion", blocks.at(str(parent)).at("newPayloadVersion")}};
    }
    // EEST supplies a finite in-memory peer. Resolve the missing branch
    // from the outstanding FCU, then use the node's normal import path.
    void peer(const Json &head) {
        require(hash(head) == hex_data(node.sync_target()), "unexpected peer head");
        node.sync_from([&](const Hash &id, const Chain &chain) {
            for (auto &entry : blocks) {
                const auto &args = entry.at("params");
                if (field<Hash>(args.at(0).at("blockHash")) == id)
                    return Block::payload(args, chain, unsigned(u64(entry.at("newPayloadVersion"))));
            }
            throw Missing("missing fixture peer block");
        });
    }
    void state(const Json &step) {
        Json tag = step.at("at");
        if (tag != "latest" && tag != "safe" && tag != "finalized")
            tag = Json{{"blockHash", hash(tag)}};
        for (auto &[addr, account] : step.at("accounts").items()) {
            for (auto &[k, v] : account.items()) {
                if (k == "storage") {
                    for (auto &[slot, value] : v.items())
                        require(quantity(rpc("eth_getStorageAt", {addr, slot, tag})) == quantity(value),
                                "storage mismatch");
                } else if (k == "code")
                    require(data_of(rpc("eth_getCode", {addr, tag})) == data_of(v), "code mismatch");
                else {
                    require(k == "nonce" || k == "balance", "unsupported state assertion");
                    auto found =
                        rpc(k == "nonce" ? "eth_getTransactionCount" : "eth_getBalance", {addr, tag});
                    require(quantity(found) == quantity(v), "account mismatch");
                }
            }
        }
    }
    void logs(const Json &step) {
        Json filter = step;
        filter.erase("type");
        filter.erase("blocks");
        auto events = rpc("eth_getLogs", {filter});
        auto got = Json::array(), want = Json::array();
        for (auto &event : events) {
            require(event.at("address") == filter.at("address"), "log address");
            auto &block = event.at("blockHash");
            if (got.empty() || got.back() != block)
                got.push_back(block);
        }
        for (auto &name : step.at("blocks"))
            want.push_back(hash(name));
        require(got == want, "log blocks");
    }
    void transaction(const Json &step) {
        auto tx = raw(step.at("tx"));
        auto id = hex_data(transaction_id(data_of(tx)));
        auto &op = step.at("type");
        if (op == "sendRawTransaction") {
            require(rpc("eth_sendRawTransaction", {tx}) == id, "submission hash");
            require(step.at("expect") == Json::array({"accepted"}), "submission result");
            return;
        }
        auto receipt = rpc("eth_getTransactionReceipt", {id});
        auto info = rpc("eth_getTransactionByHash", {id});
        Json location = nullptr;
        if (!receipt.is_null()) {
            require(receipt.at("transactionHash") == id, "receipt hash");
            location = receipt.at("blockHash");
        }
        if (!info.is_null())
            require(info.at("hash") == id && info.at("blockHash") == location, "transaction placement");
        else
            require(receipt.is_null(), "missing transaction");
        if (op == "assertReceipt")
            require(location == hash(step.value("block", Json(nullptr))), "receipt location");
        else {
            auto status = location.is_null() ? (info.is_null() ? "dropped" : "pending") : "included";
            auto &options = step.at("expect");
            require(std::find(options.begin(), options.end(), status) != options.end(),
                    "transaction status");
            if (step.contains("includedIn"))
                require(location == hash(step.at("includedIn")), "transaction block");
        }
    }

  public:
    explicit Scenario(const Json &test)
        : node(test), genesis(test.at("genesisBlockHeader").at("hash")) {
        for (auto &[name, block] : test.at("blocks").items())
            blocks[name] = block.at("payload");
        check_block("earliest", "genesis");
    }
    void run(const Json &steps) {
        for (auto &step : steps) {
            auto &op = str(step.at("type"));
            if (op == "newPayload" || op == "forkchoiceUpdated")
                engine(step);
            else if (op == "getPayload")
                proposal(step);
            else if (op == "servePeer")
                peer(step.at("head"));
            else if (op == "assertHead" || op == "awaitHead") {
                for (auto tag : {"latest", "safe", "finalized"})
                    if (step.contains(tag))
                        check_block(tag, step.at(tag));
            } else if (op == "assertCanonical") {
                for (auto &[number, expected] : step.at("blocks").items())
                    check_block(number, expected);
            } else if (op == "assertState")
                state(step);
            else if (op == "assertLogs")
                logs(step);
            else if (op == "assertReceipt" || op == "assertTxStatus" || op == "sendRawTransaction")
                transaction(step);
            else
                throw Invalid("unknown step " + op);
        }
    }
};
} // namespace
void reorg_case(const Json &test) {
    Scenario scenario(test);
    scenario.run(test.at("steps"));
}
} // namespace eth
