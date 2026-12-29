#include "trace.hpp"
#include <test/state/precompiles.hpp>
namespace eth {
Json mux_options(const Json &opts) {
    auto children = opts.value("tracerConfig", Json::object());
    if (children.is_null())
        return Json::object();
    require(children.is_object(), "expected mux tracer configuration");
    for (auto &[name, config] : children.items()) {
        require(name == "callTracer" || name == "flatCallTracer" || name == "4byteTracer" ||
                    name == "prestateTracer" || name == "noopTracer" ||
                    name == "keccak256PreimageTracer",
                "unsupported mux child tracer");
        if (config.is_null())
            config = Json::object();
        require(config.is_object(), "expected child tracer configuration");
        if (name == "keccak256PreimageTracer")
            require(config.empty(), "keccak256PreimageTracer has no options");
        require(!config.contains("timeout") && !config.contains("limit"),
                "mux budgets belong to the request");
        for (auto key : {"onlyTopCall", "withLog", "includePrecompiles", "convertParityErrors",
                         "diffMode", "includeEmpty", "disableCode", "disableStorage"})
            if (config.contains(key))
                require(config.at(key).is_boolean(), "expected boolean tracer option");
        if (name == "prestateTracer")
            require(!config.value("diffMode", false) || !config.value("includeEmpty", false),
                    "cannot use diffMode with includeEmpty");
    }
    return children;
}

// The flat child needs all frames. Apply callTracer's narrower view only
// after producing the flat rows. Log positions count visible subcalls.
void filter_mux_calls(Json &frame, Revision rev, const Json &config) {
    if (!frame.contains("calls"))
        return;
    if (config.value("onlyTopCall", false)) {
        frame.erase("calls");
        if (frame.contains("logs"))
            for (auto &log : frame.at("logs"))
                log["position"] = "0x0";
        return;
    }
    if (config.value("includePrecompiles", true))
        return;
    auto &children = frame.at("calls").get_ref<Json::array_t &>();
    std::vector<size_t> visible;
    visible.reserve(children.size() + 1);
    visible.push_back(0);
    for (size_t i = 0; i < children.size(); ++i) {
        auto &child = children[i];
        const auto &kind = str(child.at("type"));
        const bool hide = (kind == "CALL" || kind == "STATICCALL" || kind == "CALLCODE" ||
                           kind == "DELEGATECALL") && is_precompile(rev, field<Address>(child.at("to")));
        if (!hide) {
            filter_mux_calls(child, rev, config);
            if (visible.back() != i)
                children[visible.back()] = std::move(child);
        }
        visible.push_back(visible.back() + !hide);
    }
    if (frame.contains("logs"))
        for (auto &log : frame.at("logs"))
            log["position"] = qty(visible.at(u64(log.at("position"))));
    children.resize(visible.back());
    if (children.empty())
        frame.erase("calls");
}

Json trace_state(AccessRecorder &reads, const StateDiff &changes, const Json &cfg, bool apply) {
    auto &world = reads.base;
    const bool diff = cfg.value("diffMode", false), empty = cfg.value("includeEmpty", false),
               code = !cfg.value("disableCode", false), storage = !cfg.value("disableStorage", false);
    require(!diff || !empty, "cannot use diffMode with includeEmpty");
    auto pre = Json::object(), post = Json::object();
    std::set<Address> written, removed;
    if (diff)
        for (auto &addr : changes.deleted_accounts)
            if (reads.destructed.contains(addr))
                removed.insert(addr);
    for (auto &m : changes.modified_accounts) {
        written.insert(m.addr);
        for (auto &[k, v] : m.modified_storage)
            reads.touched[m.addr].insert(k);
    }
    auto account = [&](const Address &addr, const std::set<Bytes32> &keys, bool deleted = false) {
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
                if (!diff || deleted || word != Bytes32{})
                    value["storage"][hex_data(k)] = hex_data(word);
            }
        world.check();
        return value;
    };
    for (auto &[addr, keys] : reads.touched) {
        TraceBudget::check();
        auto acc = world.get_account(addr);
        if (!empty && (!acc || (!acc->nonce && !acc->balance &&
                                acc->code_hash == evmone::state::Account::EMPTY_CODE_HASH)))
            continue;
        pre[hex_data(addr)] = account(addr, keys, removed.contains(addr));
    }
    world.check();
    if (apply || diff)
        world.apply(changes);
    if (!diff)
        return pre;
    for (auto &[addr, keys] : reads.touched) {
        TraceBudget::check();
        auto id = hex_data(addr);
        if (!world.get_account(addr)) {
            // An account created and destroyed in this transaction has
            // no post-state entry, even when empty reads are requested.
            if (!pre.contains(id) && !removed.contains(addr))
                post[id] = {{"codeHash", hex_data(Hash{})}};
            continue;
        }
        auto now = account(addr, keys);
        if (!pre.contains(id)) {
            if (now.at("balance") == "0x0")
                now.erase("balance");
            if (!now.empty())
                post[id] = std::move(now);
            continue;
        }
        auto &old = pre.at(id);
        if (old.contains("codeHash") && !now.contains("codeHash")) {
            now["codeHash"] = hex_data(evmone::state::Account::EMPTY_CODE_HASH);
            if (code)
                now["code"] = "0x";
        }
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
    // The native frame observer supplies this grant on its synthetic root.
    const bool frame_tx = root.contains("stateGasReservoir");
    auto walk = [&](auto &self, const Json &f, const Json &path) -> void {
        TraceBudget::check();
        auto kind = str(f.at("type"));
        bool create = kind.starts_with("CREATE"), suicide = kind == "SELFDESTRUCT";
        Json action = {
            {"from", f.at("from")}, {"gas", f.at("gas")}, {"value", f.value("value", "0x0")}};
        Json result = {{"gasUsed", f.at("gasUsed")}};
        if (f.contains("stateGasReservoir")) {
            action["stateGasReservoir"] = f.at("stateGasReservoir");
            if (f.contains("stateGasUsed"))
                result["stateGasUsed"] = f.at("stateGasUsed");
        }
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
                else if (error == "out of gas" || error.starts_with("out of gas:") ||
                         error == "contract creation code storage out of gas" ||
                         error == "gas uint64 overflow" || error == "max code size exceeded")
                    error = "Out of gas";
                else if (error == "invalid input length" || error == "precompiled failed" ||
                         (frame_tx && error == "precompile failure"))
                    error = "Built-in failed";
                else if (error == "return data out of bounds" ||
                         (frame_tx && error == "invalid memory access"))
                    error = "Out of bounds";
                else if (error == "stack limit reached 1024 (1023)" ||
                         (frame_tx && error == "stack overflow"))
                    error = "Out of stack";
                else if (error == "invalid jump destination")
                    error = "Bad jump destination";
                else if (error.starts_with("invalid opcode") ||
                         (frame_tx && error == "undefined instruction"))
                    error = "Bad instruction";
                else if (error.starts_with("stack underflow"))
                    error = "Stack underflow";
            }
            row["error"] = error;
        }
        // The synthetic transaction root always has a receipt. A frame
        // rejected before execution has no return value, even on revert.
        const bool unexecuted = frame_tx && path.size() == 1 && !f.contains("output");
        if (!suicide &&
            (!row.contains("error") || (frame_tx && path.empty()) ||
             (!unexecuted && (row["error"] == "Reverted" || row["error"] == "execution reverted"))))
            row["result"] = std::move(result);
        auto parent = out.size();
        out.push_back(std::move(row));
        size_t count = 0;
        if (f.contains("calls"))
            for (auto &child : f.at("calls")) {
                if (!include && !(frame_tx && path.empty()) &&
                    (child.at("type") == "CALL" || child.at("type") == "STATICCALL") &&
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
