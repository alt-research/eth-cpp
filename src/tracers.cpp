#include "trace.hpp"
#include <test/state/precompiles.hpp>
namespace eth {
Json trace_state(AccessRecorder &reads, const StateDiff &changes, const Json &cfg, bool apply) {
    auto &world = reads.base;
    const bool diff = cfg.value("diffMode", false), empty = cfg.value("includeEmpty", false),
               code = !cfg.value("disableCode", false), storage = !cfg.value("disableStorage", false);
    auto pre = Json::object(), post = Json::object();
    std::set<Address> written;
    for (auto &m : changes.modified_accounts) {
        written.insert(m.addr);
        auto &keys = reads.touched[m.addr];
        for (auto &[k, v] : m.modified_storage)
            keys.insert(k);
    }
    auto account = [&](const Address &addr, const std::set<Bytes32> &keys) {
        auto acc = world.get_account(addr);
        Json value = {{"balance", qty(acc ? acc->balance : uint256{})}};
        if (acc) {
            if (acc->nonce)
                value["nonce"] = acc->nonce;
            if (acc->code_hash != evmone::state::Account::EMPTY_CODE_HASH) {
                value["codeHash"] = hex_data(acc->code_hash);
                if (code)
                    value["code"] = hex_data(world.get_account_code(addr));
            }
        }
        if (storage && (acc || written.contains(addr)))
            for (auto &k : keys) {
                auto word = world.get_storage(addr, k);
                if (!diff || word != Bytes32{})
                    value["storage"][hex_data(k)] = hex_data(word);
            }
        world.check();
        return value;
    };
    for (auto &[addr, keys] : reads.touched) {
        if (!empty && !world.get_account(addr))
            continue;
        pre[hex_data(addr)] = account(addr, keys);
    }
    world.check();
    if (apply || diff)
        world.apply(changes);
    if (!diff)
        return pre;
    for (auto &[addr, keys] : reads.touched) {
        auto id = hex_data(addr);
        if (!world.get_account(addr)) {
            // An account created and destroyed in this transaction has
            // no post-state entry, even when empty reads are requested.
            bool removed = reads.destructed.contains(addr) &&
                           std::find(changes.deleted_accounts.begin(), changes.deleted_accounts.end(),
                                     addr) != changes.deleted_accounts.end();
            if (!pre.contains(id) && !removed)
                post[id] = {{"codeHash", hex_data(Hash{})}};
            continue;
        }
        auto now = account(addr, keys);
        if (!pre.contains(id)) {
            if (now.at("balance") == "0x0")
                now.erase("balance");
            post[id] = std::move(now);
            continue;
        }
        auto &old = pre.at(id);
        if (old == now) {
            pre.erase(id);
            continue;
        }
        if (now.contains("storage") && old.contains("storage")) {
            for (auto &key : keys) {
                auto k = hex_data(key);
                if (old["storage"].contains(k) && now["storage"].contains(k) &&
                    now["storage"][k] == old["storage"][k]) {
                    old["storage"].erase(k);
                    now["storage"].erase(k);
                }
            }
            if (old["storage"].empty())
                old.erase("storage");
            if (now["storage"].empty())
                now.erase("storage");
        }
        for (auto k : {"balance", "nonce", "code", "codeHash"})
            if (now.contains(k) && old.contains(k) && old.at(k) == now.at(k))
                now.erase(k);
        post[id] = std::move(now);
    }
    world.check();
    return Json{{"pre", std::move(pre)}, {"post", std::move(post)}};
}
Json flat_trace(const Header &h, const Hash &id, size_t index, const Json &root, const Json &cfg) {
    auto out = Json::array();
    auto include = cfg.value("includePrecompiles", false);
    auto walk = [&](auto &self, const Json &f, const Json &path) -> void {
        auto kind = str(f.at("type"));
        bool create = kind.starts_with("CREATE"), suicide = kind == "SELFDESTRUCT";
        Json action = {
            {"from", f.at("from")}, {"gas", f.at("gas")}, {"value", f.value("value", "0x0")}};
        Json result = {{"gasUsed", f.at("gasUsed")}};
        if (create) {
            action["creationMethod"] = kind == "CREATE2" ? "create2" : "create";
            action["init"] = f.at("input");
            if (f.contains("to"))
                result["address"] = f.at("to");
            result["code"] = f.value("output", "0x");
        } else if (suicide) {
            action = {
                {"address", f.at("from")}, {"refundAddress", f.at("to")}, {"balance", f.at("value")}};
        } else {
            for (auto &c : kind)
                c = char(std::tolower(static_cast<unsigned char>(c)));
            action["callType"] = kind;
            action["to"] = f.at("to");
            action["input"] = f.at("input");
            result["output"] = f.value("output", "0x");
        }
        Json row = {{"type", create    ? "create"
                             : suicide ? "suicide"
                                       : "call"},
                    {"action", std::move(action)},
                    {"traceAddress", path},
                    {"transactionPosition", index},
                    {"transactionHash", hex_data(id)},
                    {"blockHash", hex_data(h.hash)},
                    {"blockNumber", h.number}};
        if (id == Hash{}) {
            row["transactionHash"] = nullptr;
            row["blockHash"] = nullptr;
            row["blockNumber"] = 0;
        }
        if (f.contains("error")) {
            auto error = str(f.at("error"));
            if (cfg.value("convertParityErrors", false)) {
                if (error == "execution reverted")
                    error = "Reverted";
                else if (error == "out of gas")
                    error = "Out of gas";
                else if (error == "invalid jump destination")
                    error = "Bad jump destination";
                else if (error.starts_with("invalid opcode"))
                    error = "Bad instruction";
                else if (error.starts_with("stack underflow"))
                    error = "Stack underflow";
            }
            row["error"] = error;
        }
        if (!suicide && (!row.contains("error") ||
                         (row["error"] == "Reverted" || row["error"] == "execution reverted")))
            row["result"] = std::move(result);
        auto parent = out.size();
        out.push_back(std::move(row));
        size_t count = 0;
        if (f.contains("calls"))
            for (auto &child : f.at("calls")) {
                if (!include && child.contains("to") && str(child.at("type")).ends_with("CALL") &&
                    is_precompile(h.rev, field<Address>(child.at("to"))))
                    continue;
                auto next = path;
                next.push_back(count++);
                self(self, child, next);
            }
        out.at(parent)["subtraces"] = count;
    };
    walk(walk, root, Json::array());
    return out;
}
} // namespace eth
