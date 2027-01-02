#include "node.hpp"
#include "storage_rpc.hpp"
#include "graphql.hpp"
#include "trace.hpp"
#include "bogota.hpp"
#include "interpreter.hpp"
#include "orbit_evm.hpp"
#include "frame.hpp"
#include <test/state/precompiles.hpp>
#include <evmone/delegation.hpp>
#include <evmone/execution_state.hpp>
#include <evmone/instructions_traits.hpp>
#include <algorithm>
#include <set>
#include <simdjson.h>
namespace eth {
namespace {
// A caller can choose a different execution path at a lower gas limit.
// Keep the original search for code that observes gas or runs other code.
// PUSH operands are data, including any zero padding beyond the end.
bool direct_estimate(View code) {
    if (is_code_delegated(code))
        return false;
    for (size_t pc = 0; pc < code.size(); ++pc) {
        const auto op = code[pc];
        if (op == OP_GAS || op == OP_CALL || op == OP_CALLCODE || op == OP_DELEGATECALL ||
            op == OP_STATICCALL || op == OP_CREATE || op == OP_CREATE2)
            return false;
        if (op >= OP_PUSH1 && op <= OP_PUSH32)
            pc += op - OP_PUSH1 + 1;
    }
    return true;
}

Json nodes(const std::vector<bytes> &path) {
    auto out = Json::array();
    for (auto &raw : path)
        out.push_back(hex_data(raw));
    return out;
}
} // namespace
// Re-execute from the parent, including final trie normalization. The read
// set then contains both execution paths and siblings needed for branch collapse.
Json Node::witness(const Hash &hash, bool wire_headers, size_t count) {
    // Pin the tip and follow parent hashes. Never splice together an
    // independently resolved series of canonical blocks across a reorg.
    std::vector<Hash> path(count);
    auto parent = db.header(hash);
    require(parent.number >= int64_t(count), "genesis has no execution witness");
    for (auto it = path.rbegin(); it != path.rend(); ++it) {
        *it = parent.hash;
        if (!db.body_available(*it))
            throw RpcError(4444, "Pruned history unavailable");
        parent = db.header(parent.parent_hash);
    }
    require_retained_state(parent, PrunedState::HistoryUnavailable);
    std::optional<TraceBudget> budget;
    if (count > 1)
        budget.emplace(Json{{"timeout", "120s"}});
    auto oldest = parent.number;
    std::unordered_set<Hash> programs;
    auto store = db.state();
    store.code_reads = &programs;
    for (const auto &id : path) {
        // Keep intermediate writes private. Later blocks consume them
        // before consulting the DB, so only external reads enter known.
        auto block = db.block(id);
        auto history = db.history(parent);
        execute(store, history, parent, block, db.chain, jobs);
        oldest = std::min(oldest, history.oldest);
        parent = std::move(block.h);
        if (budget) {
            TraceBudget::check();
            if (store.loaded_capacity > TraceBudget::response_limit() ||
                store.known.size() + store.writes.size() > 524288)
                throw RpcError(-32000, "witness range exceeds memory budget");
        }
    }
    auto headers = Json::array(), codes = Json::array(), state = Json::array();
    while (parent.number > oldest) {
        parent = db.header(parent.parent_hash);
        headers.push_back(wire_headers ? Json(hex_data(parent.encode())) : parent.json());
    }
    std::reverse(headers.begin(), headers.end());
    for (auto &[key, value] : store.known)
        (programs.contains(key) ? codes : state).push_back(hex_data(value));
    if (budget) {
        std::sort(codes.begin(), codes.end());
        std::sort(state.begin(), state.end());
    }
    Json result = {{"headers", std::move(headers)},
                   {"codes", std::move(codes)},
                   {"state", std::move(state)},
                   {"keys", Json::array()}};
    if (budget)
        return TraceBudget::finish(std::move(result));
    return result;
}
namespace {
Json account_proof(Store &store, const Hash &root, const StorageRequest &request, const Json &slots) {
    const auto &address = request.address;
    std::vector<bytes> path;
    auto record = read_account(store, root, address, &path);
    auto account = record.value_or(Record{});
    Json response = {{"address", hex_data(address)},
                     {"balance", qty(account.info.balance)},
                     {"nonce", qty(account.info.nonce)},
                     {"storageHash", hex_data(record ? account.storage : Hash{})},
                     {"codeHash", hex_data(record ? account.info.code_hash : Hash{})},
                     {"accountProof", nodes(path)},
                     {"storageProof", Json::array()}};
    auto &proofs = response["storageProof"].get_ref<Json::array_t &>();
    proofs.reserve(request.slots.size());
    std::unordered_map<Bytes32, size_t> seen;
    for (size_t i = 0; i < request.slots.size(); ++i) {
        const auto &key = request.slots[i];
        const bool full = str(slots[i]).size() >= 65;
        auto echo = [&] { return full ? hex_data(key) : qty(intx::be::load<uint256>(key)); };
        // Like eth_getStorageValues, reuse work only within this account and state.
        // Duplicate slot encodings can still require different key echoes.
        if (request.slots.size() >= 16 && account.storage != EMPTY_MPT_HASH) {
            const auto [it, first] = seen.try_emplace(key, i);
            if (!first) {
                proofs.push_back(proofs[it->second]);
                if (full != (str(slots[it->second]).size() >= 65))
                    proofs.back()["key"] = echo();
                continue;
            }
        }
        path.clear();
        auto value = read_slot(store, account.storage, key, &path);
        auto &entry = proofs.emplace_back();
        entry["key"] = echo();
        entry["value"] = qty(intx::be::load<uint256>(value));
        entry["proof"] = nodes(path);
    }
    return response;
}
} // namespace
Json Node::proof(const Json &args, bool multi) {
    constexpr size_t limit = 1024;
    size_t n = multi ? 1 : 2;
    require(args.size() == n || args.size() == n + 1, "invalid proof arguments");
    std::vector<StorageRequest> requests;
    if (multi) {
        require(args[0].is_array() && args[0].size() <= limit, "invalid proof targets");
        requests.reserve(args[0].size());
        size_t remaining = limit;
        for (const auto &target : args[0]) {
            require(target.is_array() && target.size() == 2 && target[1].is_array() &&
                        target[1].size() <= remaining,
                    "invalid proof target or too many slots");
            remaining -= target[1].size();
            requests.emplace_back(target[0], target[1], StorageRequest::Kind::MultiProof);
        }
    } else {
        require(args[1].is_array(), "invalid proof slots");
        if (args[1].size() > limit)
            throw RpcError(-32602, "too many storage keys requested (max " + std::to_string(limit) +
                                       ", got " + std::to_string(args[1].size()) + ")");
        requests.emplace_back(args[0], args[1], StorageRequest::Kind::Proof);
    }
    // All targets share one root. Pending samples keep a private read set.
    const auto pruned = multi ? PrunedState::Legacy : PrunedState::HistoryUnavailable;
    auto [header, store] =
        state_at(args.size() == n || (multi && args[n].is_null()) ? Json("latest") : args[n], pruned);
    Database::RpcReads reads(db, store, args.size() > n && args[n] == "pending");
    if (!multi)
        return account_proof(store, header.state_root, requests.front(), args[1]);
    Json proofs = Json::array();
    for (size_t i = 0; i < requests.size(); ++i)
        proofs.push_back(account_proof(store, header.state_root, requests[i], args[0][i][1]));
    return proofs;
}
// Solidity Error(string) and Panic(uint256), as in geth accounts/abi.UnpackRevert.
// Keep the original bytes for the caller even if there is no printable reason.
std::optional<std::string> unpack_revert(View data) {
    if (data.size() < 36)
        return {};
    const auto selector = intx::be::unsafe::load<uint32_t>(data.data());
    const auto word = intx::be::unsafe::load<uint256>(data.data() + 4);
    if (selector == 0x4e487b71) {
        // Never narrow a 256-bit unknown code into a known one.
        if (word <= 0xff) {
            switch (uint8_t(word)) {
            case 0x00:
                return "generic panic";
            case 0x01:
                return "assert(false)";
            case 0x11:
                return "arithmetic underflow or overflow";
            case 0x12:
                return "division or modulo by zero";
            case 0x21:
                return "enum overflow";
            case 0x22:
                return "invalid encoded storage byte array accessed";
            case 0x31:
                return "out-of-bounds array access; popping on an empty array";
            case 0x32:
                return "out-of-bounds access of an array or bytesN";
            case 0x41:
                return "out of memory";
            case 0x51:
                return "uninitialized function";
            }
        }
        return "unknown panic code: " + qty(word);
    }
    if (selector != 0x08c379a0 || word != 32 || data.size() < 68)
        return {};
    const auto size = intx::be::unsafe::load<uint256>(data.data() + 36);
    if (size > data.size() - 68 || size > max_revert_message)
        return {};
    const std::string_view text{reinterpret_cast<const char *>(data.data() + 68), size_t(size)};
    // RpcError is transmitted via what(). Don't emit a truncated or invalid JSON string.
    if (text.find('\0') != std::string_view::npos || !simdjson::validate_utf8(text))
        return {};
    return std::string{text};
}

std::string revert_reason(View data) {
    if (auto reason = unpack_revert(data))
        return "execution reverted: " + *reason;
    return "execution reverted";
}

namespace {
Address created(const Transaction &tx) {
    auto hash = digest(rlp::encode_tuple(tx.sender, tx.nonce));
    return fixed<Address>({hash.bytes + 12, 20});
}
} // namespace
// A type-6 call carries its own approval program. Preserve every signed
// field, run normal proof verification, and discard the resulting state.
bytes frame_envelope(const Json &call, Header &h, World &state, bool strict, int invalid) {
    auto amount = [&](const char *key) {
        return call.contains(key) ? quantity(call.at(key)) : uint256{};
    };
    if ((call.contains("to") && !call.at("to").is_null()) || amount("value") || amount("gasPrice") ||
        call.contains("maxFeePerGas") || call.contains("maxFeePerBlobGas") ||
        call.contains("authorizationList"))
        throw RpcError(invalid, "incompatible frame transaction fields");
    for (auto name : {"input", "data"})
        if (call.contains(name) && !data_of(call.at(name)).empty())
            throw RpcError(invalid, "frame input belongs in each frame");
    for (auto name : {"nonceKeys", "accessList"})
        if (call.contains(name) && (!call.at(name).is_array() || !call.at(name).empty()))
            throw RpcError(invalid, "frame transaction requires empty nonce keys and access list");
    if (!call.contains("frames") || !call.at("frames").is_array() || call.at("frames").empty() ||
        call.at("frames").size() > 64)
        throw RpcError(invalid, "invalid frame count");

    const auto sender = call.contains("from") ? field<Address>(call.at("from")) : Address{};
    const auto nonce = call.contains("nonce")
                           ? u64(call.at("nonce"))
                           : state.get_account(sender).value_or(StateView::Account{}).nonce;
    state.check();
    const auto fee = amount("maxFee");
    if (!strict && !fee) {
        h.base_fee = 0;
        h.blob_base_fee = 0;
    }
    bytes frames, hashes;
    for (auto &f : call.at("frames")) {
        bytes target;
        if (f.contains("target") && !f.at("target").is_null()) {
            const auto address = field<Address>(f.at("target"));
            target.assign(address.bytes, 20);
        }
        auto fields = rlp::encode(u64(f.at("mode"))) + rlp::encode(u64(f.at("flags"))) +
                      rlp::encode(target) +
                      rlp::encode_tuple(u64(f.at("executionGas")), u64(f.at("stateGas"))) +
                      rlp::encode(quantity(f.at("value"))) + rlp::encode(data_of(f.at("data")));
        frames += list(fields);
    }
    if (call.contains("blobVersionedHashes")) {
        auto &items = call.at("blobVersionedHashes");
        require(items.is_array() && items.size() <= 6, "invalid frame blob hashes");
        for (const auto &item : items)
            hashes += rlp::encode(field<Hash>(item));
    }
    return bytes{6} +
           list(rlp::encode(h.chain_id) + list({}) + rlp::encode(nonce) + rlp::encode(sender) +
                list(frames) + rlp::encode_tuple(fee, amount("maxPriorityFeePerGas")) + list(hashes));
}
namespace {
// Observe only the operands Geth and Ethrex retain for eth_createAccessList.
// A cold access can fail before the host reads it. Keep attempted operands
// outside the rollback journal, without enabling stack snapshots or logs.
class AccessListTracer final : public Tracer {
    AccessRecorder &reads;
    void on_execution_start(Revision, const evmc_message &, bytes_view) noexcept override {}
    void on_execution_end(const evmc_result &) noexcept override {}
    void on_instruction_start(uint32_t pc, const uint256 *s, int height, int64_t,
                              const ExecutionState &st) noexcept override {
        if (height < 1 || pc >= st.code.size())
            return;
        switch (st.code[pc]) {
        case OP_SLOAD:
        case OP_SSTORE: {
            auto slot = intx::be::store<Bytes32>(*s);
            reads.note(to_address(st.msg->recipient), &slot);
            break;
        }
        case OP_BALANCE:
        case OP_EXTCODESIZE:
        case OP_EXTCODECOPY:
        case OP_EXTCODEHASH:
        case OP_SELFDESTRUCT:
            reads.note(intx::be::trunc<Address>(*s));
            break;
        case OP_CALL:
        case OP_CALLCODE:
        case OP_DELEGATECALL:
        case OP_STATICCALL:
            if (height >= 5)
                reads.note(intx::be::trunc<Address>(s[-1]));
            break;
        }
    }

  public:
    explicit AccessListTracer(AccessRecorder &recorder) : reads(recorder) {}
};

// The regular interpreter is private to this thread and has no tracers.
// Reuse its context across trials. Always detach before the recorder dies,
// including when validation, execution or convergence fails.
class ObserveAccessList {
    VM &vm = interpreter().vm;

  public:
    explicit ObserveAccessList(AccessRecorder &reads) {
        if (vm.get_tracer())
            throw Missing("access-list interpreter already has a tracer");
        vm.add_tracer(std::make_unique<AccessListTracer>(reads));
    }
    ObserveAccessList(const ObserveAccessList &) = delete;
    ~ObserveAccessList() { vm.remove_tracers(); }
};

template <typename Rows> Json access_entries(const Rows &rows, bool storage_only = false) {
    auto entries = Json::array();
    for (const auto &[addr, slots] : rows) {
        if (storage_only && slots.empty())
            continue;
        auto keys = Json::array();
        for (const auto &key : slots)
            keys.push_back(hex_data(key));
        entries.push_back({{"address", hex_data(addr)}, {"storageKeys", std::move(keys)}});
    }
    return entries;
}

// A frame transaction has no EIP-2930 field. Report storage accesses
// from the one execution without inserting them into the envelope.
Json frame_slots(const AccessRecorder &reads) {
    if (reads.failure)
        std::rethrow_exception(reads.failure);
    return access_entries(reads.touched, true);
}

// Geth CreateAccessList fills partial fee fields before generating
// entries. Resolve them once, using the selected block's base fees.
// Keep a call with no execution pricing affordable by an unfunded sender.
std::optional<Json> access_fees(const Json &call, const Header &h, auto suggest_tip) {
    if (h.rev < Revision::LONDON)
        return {};
    const bool blobs = call.contains("blobVersionedHashes");
    const bool blob_cap = call.contains("maxFeePerBlobGas");
    const bool cap = call.contains("maxFeePerGas");
    const bool tip = call.contains("maxPriorityFeePerGas");
    if (blob_cap && !quantity(call.at("maxFeePerBlobGas")))
        throw RpcError(-32000, "maxFeePerBlobGas must be non-zero");
    if (call.contains("gasPrice")) {
        const auto price = quantity(call.at("gasPrice"));
        if (blobs || call.contains("authorizationList") || cap || tip)
            throw RpcError(-32000, "incompatible gasPrice fields");
        if (!price)
            throw RpcError(-32000, "gasPrice must be non-zero after London");
        return {};
    }
    if (!cap && !tip)
        return {};
    if (cap && tip) {
        if (!quantity(call.at("maxFeePerGas")))
            throw RpcError(-32000, "maxFeePerGas must be non-zero");
        if (!blobs || blob_cap)
            return {};
    }
    auto limit = [](uint256 base, uint256 premium = {}) {
        if (base > (~uint256{} - premium) / 2)
            throw RpcError(-32000, "fee cap overflow");
        return qty(base * 2 + premium);
    };
    auto adjusted = call;
    if (!tip)
        adjusted["maxPriorityFeePerGas"] = suggest_tip();
    if (!cap)
        adjusted["maxFeePerGas"] = limit(h.base_fee, quantity(adjusted.at("maxPriorityFeePerGas")));
    if (blobs && !blob_cap && h.blob_base_fee)
        adjusted["maxFeePerBlobGas"] = limit(*h.blob_base_fee);
    return adjusted;
}

#ifndef ETHCPP_BOGOTA
Json frame_call(const Json &call, Header &h, World &state, History &history, const BlobParams &blob,
                uint64_t limit, bool estimate, bool access, const Json *trace) {
    const auto raw = frame_envelope(call, h, state, false);
    AccessRecorder reads(state);
    const StateView &view = access ? static_cast<const StateView &>(reads) : state;
    FrameTransition result;
    FrameInfo info{};
    try {
        info = frame_info(raw, &h);
        require(info.gas <= limit, "frame budgets exceed call gas limit");
        if (trace) {
            Transaction root{};
            root.to = root.sender = info.sender;
            root.gas_limit = int64_t(info.gas);
            auto item = trace_tx(state, h, history, root, blob, *trace, false, nullptr, {}, 0,
                                 {.bogota = true, .frame = raw});
            if (trace->value("tracer", "") == "flatCallTracer")
                return flat_trace(h, {}, 0, item, trace->value("tracerConfig", Json::object()));
            return item;
        }
        std::optional<ObserveAccessList> observe;
        if (access)
            observe.emplace(reads);
        result = execute_frame(view, h, OrbitHashes{history}, raw, h.gas_limit, h.gas_limit,
                               max_blob_gas_per_block(blob), 0);
    } catch (const Invalid &error) {
        state.check();
        history.check();
        throw RpcError(-32000, error.what());
    }
    state.check();
    history.check();
    const auto failed = result.receipt.status != EVMC_SUCCESS;
    if (access) {
        Json out{{"accessList", frame_slots(reads)}, {"gasUsed", qty(result.receipt.gas_used)}};
        if (failed)
            out["error"] = "Transaction Reverted";
        return out;
    }
    if (failed)
        throw RpcError(3, "execution reverted", "0x");
    // The maximum gas is fixed by the signed budgets. No binary search
    // can reduce that limit without invalidating the authorization.
    return estimate ? qty(info.gas) : "0x";
}
#endif

// Explicit authorities are a Besu eth_simulateV1 extension. All other
// callers require the signed EIP-7702 tuple, including debug_traceCall.
Authorization parse_authorization(const Json &a, std::optional<Address> *authority) {
    require(a.is_object() && a.contains("chainId") && a.contains("address") && a.contains("nonce"),
            "incomplete authorization");
    Authorization entry{
        quantity(a.at("chainId")), field<Address>(a.at("address")), u64(a.at("nonce")), 0, {}, {}};
    if (a.contains("authority")) {
        require(authority && !a.contains("r") && !a.contains("s") && !a.contains("v") &&
                    !a.contains("yParity"),
                "authority requires an unsigned simulation authorization");
        *authority = field<Address>(a.at("authority"));
        return entry;
    }
    require(a.contains("r") && a.contains("s") && (a.contains("yParity") || a.contains("v")),
            "incomplete authorization signature");
    auto parity = u64(a.at(a.contains("yParity") ? "yParity" : "v"));
    if (a.contains("v"))
        require(u64(a.at("v")) == parity, "conflicting authorization parity");
    require(parity <= 255, "invalid yParity");
    entry.y_parity = uint8_t(parity);
    entry.r = quantity(a.at("r"));
    entry.s = quantity(a.at("s"));
    return entry;
}
} // namespace

#ifdef ETHCPP_BOGOTA
// Keep simulation-only identities outside the signed transaction envelope.
// Signed entries use LEVM's normal recovery, including on mixed lists.
Json bogota_authorizations(Json &items, bool simulation) {
    require(items.is_array(), "expected authorizations");
    Json authorities;
    for (size_t i = 0; i < items.size(); ++i) {
        auto &a = items.at(i);
        std::optional<Address> authority;
        auto entry = parse_authorization(a, simulation ? &authority : nullptr);
        if (authority) {
            authorities[i] = hex_data(*authority);
            a.erase("authority");
            a["r"] = a["s"] = "0x0";
        }
        a.erase("v");
        a["yParity"] = qty(entry.y_parity);
    }
    return authorities;
}
#endif

Transaction parse_call(const Json &call, Header &h, World &state, bool access_list,
                       std::map<size_t, Address> *simulated_authorities) {
    Transaction tx{};
    // RPC calls infer the envelope from the supplied fields. A bare type
    // hint alone does not introduce fees, authorizations, or blobs.
    using T = Transaction::Type;
    tx.type = h.rev >= Revision::LONDON ? T::eip1559 : T::legacy;
    if (access_list && h.rev < Revision::BERLIN)
        throw RpcError(-32000, "access lists unavailable before Berlin");
    if (h.rev < Revision::LONDON &&
        (call.contains("maxFeePerGas") || call.contains("maxPriorityFeePerGas")))
        throw RpcError(-32000, "dynamic fees unavailable before London");
    if (h.rev < Revision::LONDON && (call.contains("accessList") || access_list))
        tx.type = T::access_list;
    if (call.contains("maxFeePerBlobGas") || call.contains("blobVersionedHashes")) {
        if (h.rev < Revision::CANCUN || !call.contains("blobVersionedHashes") ||
            call.at("blobVersionedHashes").empty())
            throw RpcError(-32000, "invalid blob fields");
        require(call.at("blobVersionedHashes").is_array(), "expected blob hashes");
        tx.type = T::blob;
        for (auto &entry : call.at("blobVersionedHashes"))
            tx.blob_hashes.push_back(field<Hash>(entry));
        tx.max_blob_gas_price =
            call.contains("maxFeePerBlobGas") ? quantity(call.at("maxFeePerBlobGas")) : uint256{};
        if (tx.max_blob_gas_price == 0)
            h.blob_base_fee = 0;
    }
    if (call.contains("authorizationList")) {
        if (h.rev < Revision::PRAGUE || tx.type == T::blob)
            throw RpcError(-32000, "invalid authorization list");
        tx.type = T::set_code;
        require(call.at("authorizationList").is_array(), "expected authorizations");
        for (const auto &a : call.at("authorizationList")) {
            std::optional<Address> authority;
            auto entry = parse_authorization(a, simulated_authorities ? &authority : nullptr);
            if (authority)
                simulated_authorities->emplace(tx.authorization_list.size(), *authority);
            tx.authorization_list.push_back(entry);
        }
    }
    tx.chain_id = call.contains("chainId") ? u64(call.at("chainId")) : h.chain_id;
    // An unsigned legacy call has no EIP-155 signature. The transaction
    // validator therefore cannot enforce the request's explicit chain ID.
    if (!tx.chain_id_protected() && tx.chain_id != h.chain_id)
        throw RpcError(-32000, make_error_code(evmone::state::INVALID_CHAIN_ID).message());
    if (call.contains("from"))
        tx.sender = field<Address>(call.at("from"));
    if (call.contains("to") && !call.at("to").is_null())
        tx.to = field<Address>(call.at("to"));
    auto account = state.get_account(tx.sender);
    state.check();
    // Simulations execute at the selected state, without pool nonce checks.
    tx.nonce = account ? account->nonce : 0;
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
    if (tx.max_priority_gas_price > tx.max_gas_price)
        throw RpcError(-32000, "priority fee exceeds max fee");
    return tx;
}
// Ethrex BlockOverrideSet accepts Geth, Alloy and Erigon field names.
// Normalize before deriving BLOCKHASH history, filling simulation gaps
// or forwarding a blob fee to LEVM.
Json call_block_fields(const Json &input, bool simulation) {
    require(input.is_object(), "expected block overrides");
    static constexpr std::pair<std::string_view, const char *> aliases[] = {
        {"Number", "number"}, {"blockNumber", "number"}, {"BlockNumber", "number"},
        {"Time", "time"}, {"timestamp", "time"}, {"Timestamp", "time"},
        {"GasLimit", "gasLimit"}, {"coinbase", "feeRecipient"}, {"Coinbase", "feeRecipient"},
        {"FeeRecipient", "feeRecipient"}, {"random", "prevRandao"}, {"Random", "prevRandao"},
        {"PrevRandao", "prevRandao"}, {"baseFee", "baseFeePerGas"}, {"BaseFee", "baseFeePerGas"},
        {"BaseFeePerGas", "baseFeePerGas"}, {"BlobBaseFee", "blobBaseFee"},
        {"blobBaseFeePerGas", "blobBaseFee"}, {"Difficulty", "difficulty"}};
    auto fields = Json::object();
    for (const auto &[key, value] : input.items()) {
        require(key.size() <= 64, "unsupported block override");
        auto name = key;
        for (auto [alias, field] : aliases)
            if (alias == key) {
                name = field;
                break;
            }
        if (simulation) {
            if (key == "BeaconRoot" || key == "parentBeaconBlockRoot" || key == "ParentBeaconBlockRoot")
                name = "beaconRoot";
            else if (key == "Withdrawals")
                name = "withdrawals";
        }
        require(!fields.contains(name), "duplicate block override");
        fields.emplace(name, value);
    }
    return fields;
}

Rules override_call_block(Database &db, Header &h, History &history, const Rules &rules,
                          const Json &overrides, bool pending, CallOverride mode) {
    if (overrides.contains("number") && u64(overrides.at("number")) == uint64_t(h.number) + 1) {
        // Simulating the next block makes the selected block available
        // to BLOCKHASH, even when the selected block is genesis.
        if (pending)
            history.hashes.emplace(h.number, h.hash);
        else
            history = db.history(h);
        h.parent_hash = h.hash;
        h.parent_timestamp = h.timestamp;
    }
    override_block(h, overrides);
    const auto target = db.chain.at(h.timestamp);
    // A call or a Parity sequence can switch between Amsterdam and
    // Bogota on the same header layout and blob schedule.
    const bool crossing = target.bogota != rules.bogota;
    if (!crossing && mode == CallOverride::Debug)
        return rules;
    if (db.chain.revision(h.timestamp, h.number) != h.rev || target.blob.target != rules.blob.target ||
        target.blob.max != rules.blob.max ||
        target.blob.base_fee_update_fraction != rules.blob.base_fee_update_fraction)
        throw RpcError(-32000, "block override crosses fork activation");
    return target;
}

Json Node::simulate(const Json &args, bool estimate, bool access_list, const Json *trace,
                    const PendingBlock *candidate) {
    std::optional<TraceBudget> request;
    if (trace)
        request.emplace(*trace);
    const size_t max_params = trace ? 2 : access_list ? 3 : 4;
    require(!args.empty() && args.size() <= max_params && args.at(0).is_object(),
            "expected call, optional block and supported overrides");
    const auto &call = args.at(0);
    std::optional<PendingBlock> sample;
    if (!candidate && args.size() > 1 && args[1] == "pending")
        candidate = &sample.emplace(pending_block());
    auto hash = candidate || args.size() < 2 || args.at(1).is_null() ? db.tag("latest")
                                                                     : resolve_tag(args.at(1));
    if (!db.has(hash))
        throw RpcError(trace ? -32000 : -32001, "Unknown block");
    auto h = candidate ? candidate->block.h : db.header(hash);
    if (!candidate && !trace)
        require_retained_state(h);
    auto rules = db.chain.at(h.timestamp);
    if (trace && rules.bogota)
        request->bogota();
    bool frame_fields = false;
    for (auto &[k, v] : call.items()) {
        if (k == "frames" || k == "maxFee" || k == "nonceKeys") {
            frame_fields = true;
            continue;
        }
        require(k == "from" || k == "to" || k == "gas" || k == "value" || k == "input" || k == "data" ||
                    k == "nonce" || k == "chainId" || k == "gasPrice" || k == "maxFeePerGas" ||
                    k == "maxPriorityFeePerGas" || k == "accessList" || k == "type" ||
                    k == "maxFeePerBlobGas" || k == "blobVersionedHashes" || k == "authorizationList",
                "unsupported call field");
    }
    if (h.excess_blob_gas)
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    const bool indexed = trace && trace->contains("txIndex") && !trace->at("txIndex").is_null();
    require(!candidate || hash == h.parent_hash, "stale pending call");
    History history;
    auto root = h.state_root;
    if (h.number) {
        auto parent = db.header(h.parent_hash);
        h.parent_timestamp = parent.timestamp;
        history = db.history(parent);
        if (indexed)
            root = parent.state_root;
    } else if (indexed)
        throw RpcError(-32000, "no transaction in genesis");
    auto store = db.state();
    // A trace at a transaction index starts on the parent and replays the
    // selected prefix. It must not observe the candidate's later writes.
    if (candidate && !indexed)
        store.base = &candidate->store;
    World state(store, root);
    // Geth and Reth accept positional overrides for public calls, while
    // debug_traceCall nests them in its options object.
    auto option = [&](size_t index, const char *name) -> const Json * {
        if (trace)
            return trace->contains(name) ? &trace->at(name) : nullptr;
        return args.size() > index && !args.at(index).is_null() ? &args.at(index) : nullptr;
    };
    if (indexed) {
        auto index = u64(trace->at("txIndex"));
        // The LEVM prefix runner truncates the transaction list. Consume our
        // own sample when possible and keep any caller-owned block intact.
        auto block = sample ? std::move(sample->block) : candidate ? candidate->block : db.block(hash);
        // Geth also permits index zero on an empty non-genesis block.
        if (index != 0 && index >= block.txs.size())
            throw RpcError(-32000, "transaction index out of range");
        if (h.rev < Revision::PARIS)
            h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
        if (rules.bogota) {
#ifdef ETHCPP_BOGOTA
            replay_bogota_prefix(store, root, state, history, block, index, rules.blob);
#else
            replay_native_bogota(state, h, history, rules.blob, std::span{block.txs}.first(index));
#endif
        } else
            replay_prefix(state, h, history, rules.blob, std::span{block.txs}.first(index));
    }
    // Prefix replay uses the selected block. Only the new call sees
    // the overridden environment, including its frame and precompile rules.
    Json block_overrides;
    if (const auto *input = option(3, "blockOverrides")) {
        block_overrides = call_block_fields(*input);
        rules = override_call_block(db, h, history, rules, block_overrides, candidate != nullptr,
                                    trace ? CallOverride::Debug : CallOverride::Direct);
        if (trace && rules.bogota)
            request->bogota();
    }
    require(!frame_fields || rules.bogota, "unsupported call field");
    if (rules.bogota && call.contains("chainId") && u64(call.at("chainId")) != h.chain_id)
        throw RpcError(-32000, "wrong chain id");
    std::optional<Json> priced;
    std::optional<SimulationHashes> hashes;
    Json *moves = nullptr;
#ifdef ETHCPP_BOGOTA
    Json dispatch;
    const bool blob_override = block_overrides.contains("blobBaseFee");
    if (rules.bogota)
        moves = &dispatch;
    auto bogota_input = [&](uint64_t gas) {
        Json input = priced ? *priced : call;
        input["gas"] = qty(gas);
        if (!input.contains("to"))
            input["to"] = nullptr;
        if (input.contains("input") && input.contains("data")) {
            require(input.at("input") == input.at("data"), "ambiguous call input");
            input.erase("data");
        }
        if (input.contains("authorizationList"))
            bogota_authorizations(input.at("authorizationList"), false);
        Json args;
        args["call"] = std::move(input);
        if (!dispatch.empty())
            args["dispatch"] = dispatch;
        if (blob_override)
            args["blobBaseFee"] = qty(*h.blob_base_fee);
        return args;
    };
#endif
    if (auto overrides = option(2, "stateOverrides")) {
        // Install dispatch only after any requested transaction prefix.
        // It stays in scope across all gas and access-list trials.
        override_accounts(state, h.rev, *overrides, hashes.emplace(history), moves);
#ifdef ETHCPP_BOGOTA
        // LEVM reads through the root instead of World. Commit only
        // to this request's scratch store, once for all gas trials.
        if (rules.bogota && !trace)
            h.state_root = state.commit();
#endif
    }
    if (h.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    const bool frame = rules.bogota && (call.contains("frames") || call.contains("maxFee") ||
                                        (call.contains("nonceKeys") && !call.at("nonceKeys").empty()) ||
                                        (call.contains("type") && u64(call.at("type")) == 6));
    if (frame) {
        if (const auto blobs = call.find("blobVersionedHashes"); blobs != call.end())
            require(blobs->size() <= MAX_TX_BLOB_COUNT, "too many frame blobs");
    } else if (!trace && call.contains("maxFeePerBlobGas")) {
        // Ordinary calls reject a lone blob fee cap even before Cancun.
        // Check before access-list pricing can supply defaults.
        const auto blobs = call.find("blobVersionedHashes");
        if (blobs == call.end() || blobs->empty())
            throw RpcError(-32000, "maxFeePerBlobGas specified without blobVersionedHashes");
    }
    // A hint below the fork's base cost cannot fund any ordinary
    // transaction. Estimate from the normal allowance in that case.
    // Frame gas is a separate budget and remains binding.
    const uint64_t base_gas = h.rev >= Revision::AMSTERDAM ? 12000 : 21000;
    // A frame's aggregate gas may exceed either individual block pool.
    auto limit = rpc_gas_budget();
    if (!frame)
        limit = std::min<uint64_t>(h.gas_limit, limit);
    if (auto gas = call.find("gas"); gas != call.end()) {
        const auto requested = u64(*gas);
        if (!estimate || frame || requested >= base_gas)
            limit = std::min(limit, requested);
    }
    // Both backends decode devnet 1 frames. The earlier wire and
    // signature rules cannot be simulated by that decoder.
    if (frame && db.chain.legacy_queues)
        throw RpcError(-32000, "frames require Hegota devnet 1");
#ifdef ETHCPP_BOGOTA
    if (frame && limit > uint64_t(h.gas_limit)) {
        // LEVM's generic calls take a single allowance. Enforce both block
        // dimensions before lifting that allowance above the block limit.
        auto env = h;
        const auto raw = frame_envelope(call, env, state, false);
        try {
            require(frame_fits_pool_gas(raw, uint64_t(h.gas_limit)), "frame block gas capacity");
        } catch (const Invalid &error) {
            // This extra capacity check decodes the envelope before LEVM.
            // Preserve frame_call's transaction error for invalid envelopes.
            throw RpcError(-32000, error.what());
        }
    }
#else
    if (frame) {
        auto item =
            frame_call(call, h, state, history, rules.blob, limit, estimate, access_list, trace);
        if (trace)
            return TraceBudget::finish(std::move(item));
        return item;
    }
#endif
    if (access_list && !frame)
        priced = access_fees(call, h, [&] { return fees("eth_maxPriorityFeePerGas", Json::array()); });
    auto tx = frame ? Transaction{} : parse_call(priced ? *priced : call, h, state, access_list);
#ifdef ETHCPP_BOGOTA
    // Ordinary debug calls go through the same fee and envelope checks
    // before LEVM decodes the input. Frames use their own budget rules.
    if (rules.bogota && trace) {
        Block b;
        b.h = h;
        auto input = bogota_input(limit);
        return TraceBudget::finish(
            trace_bogota(store, history, state.commit(), b, rules.blob, *trace, &input));
    }
#endif
    auto account = state.get_account(tx.sender);
    state.check();
    const CallValidation validation(state, tx.sender);
    // LEVM handles disabled fees in its own call environment.
    bool zero_price = !tx.max_gas_price && !tx.max_priority_gas_price;
#ifdef ETHCPP_BOGOTA
    if (rules.bogota && access_list && frame) {
        AccessRecorder reads(state);
        auto out = access_bogota(store, history, h, rules.blob, bogota_input(limit), reads);
        out["accessList"] = frame_slots(reads);
        return out;
    }
    zero_price = zero_price && !rules.bogota;
#endif
    if (zero_price)
        h.base_fee = 0;
    if (h.rev == Revision::OSAKA)
        limit = std::min<uint64_t>(limit, MAX_TX_GAS_LIMIT);
    if (estimate && tx.max_gas_price != 0 && account && account->balance >= tx.value) {
        auto available = account->balance - tx.value;
        if (!tx.blob_hashes.empty()) {
            // Reserve the full EIP-4844 fee cap, as validation does. A cap
            // times blob gas can exceed 256 bits even on a funded account.
            auto cost = intx::umul(uint256{tx.blob_gas_used()}, tx.max_blob_gas_price);
            if (cost >= available)
                throw RpcError(-32000, "insufficient funds for blob and execution gas");
            available -= uint256{cost};
        }
        auto affordable = available / tx.max_gas_price;
        if (affordable < limit)
            limit = uint64_t(affordable);
    }
    // Amsterdam read-only calls and their traces can spend the entire
    // allowance on execution. Keep the transaction limits for estimates
    // and access lists. Bogota handles this in its own transition.
    const bool relaxed = !estimate && !access_list && !rules.bogota &&
                         h.rev >= Revision::AMSTERDAM && limit > MAX_TX_GAS_LIMIT;
    auto &[vm, context] = interpreter();
    if (trace) {
        tx.gas_limit = limit;
        auto result =
            trace_tx(state, h, history, tx, rules.blob, *trace, false, nullptr, {}, 0,
                     {.bogota = rules.bogota,
                      .relaxed_call = relaxed,
                      .call_validation = rules.bogota ? &validation : nullptr});
        if (trace->value("tracer", "") == "flatCallTracer")
            result = flat_trace(h, {}, 0, result, trace->value("tracerConfig", Json::object()));
        return TraceBudget::finish(std::move(result));
    }
    // Use the pre-refund peak recorded by the simulation host. A storage
    // refund lowers the bill but cannot fund the operation that earns it.
    const bool track_peak = estimate && !rules.bogota;
    const BlockHashes *block_hashes = &history;
    if (track_peak) {
        if (!hashes)
            hashes.emplace(history);
        hashes->fee_context = nullptr;
        block_hashes = &*hashes;
    }
    auto run = [&](const StateView &view, TransactionProperties props) {
#ifndef ETHCPP_BOGOTA
        if (rules.bogota)
            return bogota_transition(view, h, history, tx, interpreter(), props,
                                     !estimate && !access_list);
#endif
        return transition(view, h, *block_hashes, tx, h.rev, vm, context, props);
    };
    if (access_list) {
        AccessRecorder trace(state);
        trace.fee_recipient = h.coinbase;
        // EIP-7702 warms the recovered authority before its code and
        // nonce checks. Do this once, and leave oversized lists to the
        // validator without doing extra recoveries (at least 3000 gas each).
        if (tx.authorization_list.size() <= limit / 3000) {
            for (const auto &auth : tx.authorization_list) {
                if ((auth.chain_id && auth.chain_id != tx.chain_id) || auth.nonce == UINT64_MAX)
                    continue;
                if (auto authority = recover_authority(auth))
                    trace.authorities.insert(*authority);
            }
        }
        std::optional<ObserveAccessList> observe;
        auto to = tx.to.value_or(created(tx));
        for (auto &[address, keys] : tx.access_list)
            trace.touched[address].insert(keys.begin(), keys.end());
        auto normalized = [&] {
            decltype(tx.access_list) next;
            for (const auto &[addr, keys] : trace.touched) {
                if (keys.empty() && (addr == tx.sender || addr == to ||
                                     is_precompile(h.rev, precompile_target(history, addr))))
                    continue;
                auto &entry = next.emplace_back();
                entry.first = addr;
                entry.second.assign(keys.begin(), keys.end());
            }
            return next;
        };
        // Excluded and duplicate entries must not inflate intrinsic gas
        // before the first trial. This applies only to list generation.
        tx.access_list = normalized();
        tx.gas_limit = limit;
        auto trial = [&] {
#ifdef ETHCPP_BOGOTA
            if (rules.bogota) {
                auto input = bogota_input(limit);
                input["call"]["accessList"] = access_entries(tx.access_list);
                return access_bogota(store, history, h, rules.blob, input, trace);
            }
#endif
            auto valid = validate_transaction(validation, h, tx, h.rev, h.gas_limit, h.gas_limit,
                                              max_blob_gas_per_block(rules.blob));
            state.check();
            if (auto e = std::get_if<std::error_code>(&valid))
                throw RpcError(-32000, e->message());
            if (!observe)
                observe.emplace(trace);
            auto result = run(trace, std::get<TransactionProperties>(valid));
            state.check();
            history.check();
            Json out{{"gasUsed", qty(result.gas_used)}};
            if (result.status != EVMC_SUCCESS)
                out["error"] = result.status == EVMC_REVERT ? "execution reverted"
                                                            : evmc_status_code_to_string(result.status);
            return out;
        };
        // Warming the previous pass's accesses changes both intrinsic and
        // execution gas. A GAS-dependent branch can then touch more slots.
        for (size_t i = 0; i < 16; ++i) {
            auto out = trial();
            if (trace.failure)
                std::rethrow_exception(trace.failure);
            auto next = normalized();
            if (next == tx.access_list) {
                out["accessList"] = access_entries(tx.access_list);
                return out;
            }
            tx.access_list = std::move(next);
        }
        throw RpcError(-32000, "access list did not stabilize");
    }
    // Every trial starts at the identical root. Never apply the resulting diff.
    bool needs_deployment = false;
    uint64_t measured = 0;
    int64_t minimum = 0;
    const auto validate = relaxed ? validate_relaxed_call : validate_transaction;
    auto trial = [&](int64_t gas, bool mandatory) -> std::optional<bytes> {
#ifdef ETHCPP_BOGOTA
        if (rules.bogota)
            return simulate_bogota(store, history, h, rules.blob, bogota_input(gas),
                                   estimate ? &measured : nullptr, mandatory);
#endif
        tx.gas_limit = gas;
        auto check = validate(validation, h, tx, h.rev, h.gas_limit, h.gas_limit,
                              max_blob_gas_per_block(rules.blob));
        state.check();
        if (auto e = std::get_if<std::error_code>(&check)) {
            if (mandatory)
                throw RpcError(-32000, e->message());
            return {};
        }
        const auto &props = std::get<TransactionProperties>(check);
        if (mandatory && track_peak) {
            // The validator has already computed the fork's intrinsic cost,
            // calldata floor and state gas reservation. Reuse the same bound.
            auto intrinsic = gas - props.execution_gas_limit - props.state_gas_limit;
            minimum = std::max(intrinsic, props.min_gas_cost);
        }
        auto result = run(state, props);
        state.check();
        history.check();
        if (result.status == EVMC_SUCCESS) {
            measured = track_peak ? hashes->peak : result.block_gas_used;
            if (!tx.to && (!estimate || h.rev == Revision::FRONTIER)) {
                // Frontier can report success after unaffordable code deposit
                // and leave the new account empty. Do not quote that lower
                // limit when the initial run actually installed code.
                auto addr = created(tx);
                for (auto &entry : result.state_diff.modified_accounts)
                    if (entry.addr == addr && entry.code) {
                        if (!estimate)
                            return std::move(*entry.code);
                        if (mandatory)
                            needs_deployment = !entry.code->empty();
                        if (!entry.code->empty())
                            return bytes{};
                    }
                if (needs_deployment)
                    return {};
            }
            return estimate ? bytes{} : bytes{result.output};
        }
        if (!mandatory)
            return {};
        if (result.status == EVMC_REVERT)
            throw RpcError(3, revert_reason(result.output), hex_data(result.output));
        throw RpcError(-32000, evmc_status_code_to_string(result.status));
    };
    auto result = trial(limit, true);
    if (!estimate)
        return hex_data(*result);
#ifdef ETHCPP_BOGOTA
    // LEVM has executed the signed frames and checked the caller's limit.
    // Lowering the RPC allowance cannot change the signed reservation.
    if (frame && call.contains("frames") && call.at("frames").is_array()) {
        if (!measured || measured > limit)
            throw Missing("invalid LEVM frame reservation");
        return qty(measured);
    }
#endif
    int64_t lo = base_gas - 1, hi = limit;
    auto fixed_path = [&] {
        // Prepaid fees can change the sender balance seen during execution.
        if (tx.max_gas_price != 0 || !tx.authorization_list.empty())
            return false;
        if (!tx.to)
            return direct_estimate(tx.data);
        if (is_precompile(h.rev, precompile_target(history, *tx.to)))
            return false;
        const auto code = state.get_account_code(*tx.to);
        state.check();
        return direct_estimate(code);
    };
    // Peak consumption is only a hint. Verify the proposed limit and test
    // its predecessor before stopping unless already at the protocol floor.
    // If the predecessor succeeds, bisect below that proven upper bound.
    if (track_peak && measured >= uint64_t(minimum) && measured <= limit &&
        (measured == uint64_t(minimum) || fixed_path())) {
        auto candidate = static_cast<int64_t>(measured);
        if (candidate == hi || trial(candidate, false)) {
            if (candidate == minimum || !trial(candidate - 1, false))
                return qty(candidate);
            hi = candidate - 1;
        }
    } else if (rules.bogota && tx.to && tx.authorization_list.empty() && measured > uint64_t(lo) &&
               measured <= limit && !is_precompile(h.rev, precompile_target(history, *tx.to)) &&
               (!moves || moves->empty())) {
        // Keep the Bogota transfer shortcut independent of the EVM validator.
        auto recipient = state.get_account(*tx.to);
        state.check();
        const auto candidate = measured;
        if ((!recipient || recipient->code_hash == evmone::state::Account::EMPTY_CODE_HASH) &&
            (candidate == limit || trial(candidate, false)))
            return qty(candidate);
    }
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
