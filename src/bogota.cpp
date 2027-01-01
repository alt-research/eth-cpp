#include "bogota.hpp"
#include "block_size.hpp"
#include "node.hpp"
#include "stateless.hpp"
#include "trace.hpp"
#include "frame.hpp"
#include "opcode_gas.hpp"
#include <bit>
#include <charconv>
#include <test/state/precompiles.hpp>
#include <test/state/state_diff.hpp>

namespace eth {
namespace {
// All input slices are borrowed for one call. A failed storage read, panic, or
// adapter protocol error is a local failure, never an invalid-block verdict.
enum class Mode : uint8_t {
    Block,
    StateTest,
    Pool,
    Call,
    Estimate,
    Trace,
    Prefix,
    Simulate,
    AccessList,
    Parity,
    Reselect
};
struct Call {
    void *context;
    ptrdiff_t (*read)(void *, uint32_t, const uint8_t *, size_t, uint8_t *, size_t);
    void (*emit)(void *, uint32_t, const uint8_t *, size_t);
    uint64_t chain;
    uint32_t target, maximum;
    uint64_t fraction;
    Address deposit;
    Mode mode;
    const char *rpc;
    size_t rpc_len;
};
static_assert(offsetof(Call, mode) == 68 && offsetof(Call, rpc) == 72 && sizeof(Call) == 88);
extern "C" int32_t bogota_execute(const Call *, const uint8_t *, size_t);

using FrameChecks = std::map<size_t, std::vector<TraceFrameUsage>>;
struct PoolSize {
    const Block &candidate;
    ProposalSize committed;
    std::optional<ProposalSize> projected;
};
struct Context {
    Store &store;
    BlockHashes &history;
    Hash root;
    World world;
    StateDiff updates;
    Result out;
    std::vector<Hash> blobs;
    std::exception_ptr failure;
    std::string error;
    std::optional<bytes> output;
    Json traces;
    FrameChecks *frame_checks = nullptr;
    PoolSize *pool_size = nullptr;
    Block *simulation = nullptr;
    AccessRecorder *reads = nullptr;
    uint64_t remaining = UINT64_MAX;
    int rpc_code = -32000;
    bool revert = false;
    std::optional<Hash> expected_code;
    uint64_t gas = 0;
    BloomFilter bloom{};
    Hash logs = EmptyListHash;
    Context(Store &s, BlockHashes &h, const Hash &r) : store(s), history(h), root(r), world(s, r) {}

    bytes read(uint32_t kind, View key) {
        switch (kind) {
        case 0:
            if (reads)
                reads->account_read(fixed<Address>(key));
            return lookup(store, root, path_of(fixed<Address>(key)));
        case 1: {
            if (reads) {
                auto slot = fixed<Bytes32>(key.substr(20));
                reads->note(fixed<Address>(key.substr(0, 20)), &slot);
            }
            auto value =
                world.get_storage(fixed<Address>(key.substr(0, 20)), fixed<Bytes32>(key.substr(20)));
            world.check();
            return {value.bytes, 32};
        }
        case 2: {
            auto hash = fixed<Hash>(key);
            if (hash == evmone::state::Account::EMPTY_CODE_HASH)
                return {};
            if (store.code_reads)
                store.code_reads->insert(hash);
            return store.get(hash);
        }
        case 3: {
            require(key.size() == 8, "bad block number");
            auto hash = history.get_block_hash(intx::be::unsafe::load<uint64_t>(key.data()));
            return {hash.bytes, 32};
        }
        case 4: {
            // Project the original signed bytes with the native EIP-7934
            // calculation. A rejected transaction never commits the projection.
            if (!pool_size || key.size() != 16)
                throw Missing("unexpected LEVM pool projection");
            auto index = intx::be::unsafe::load<uint64_t>(key.data());
            auto blobs = intx::be::unsafe::load<uint64_t>(key.data() + 8);
            pool_size->projected = pool_size->committed;
            auto &raw = pool_size->candidate.txs.at(index);
            return bytes{uint8_t(pool_size->projected->append(raw, blobs))};
        }
        default:
            throw Missing("unknown LEVM read");
        }
    }

    void finish_code() {
        if (!expected_code)
            return;
        auto &code = updates.modified_accounts.back().code;
        if (!code)
            code = store.get(*expected_code);
        if (digest(*code) != *expected_code)
            throw Missing("bad LEVM code update");
        expected_code.reset();
    }
    void change(View v) {
        finish_code();
        require(v.size() >= 21, "short account update");
        auto addr = fixed<Address>(v.substr(0, 20));
        if (reads)
            reads->note(addr);
        auto flags = v[20];
        v.remove_prefix(21);
        if (flags & 3)
            updates.deleted_accounts.push_back(addr);
        if (flags & 1)
            return;
        auto &m = updates.modified_accounts.emplace_back();
        m.addr = addr;
        auto prev = world.get_account(addr);
        world.check();
        if (flags & 4) {
            require(v.size() >= 72, "short account info");
            m.nonce = intx::be::unsafe::load<uint64_t>(v.data());
            m.balance = intx::be::unsafe::load<uint256>(v.data() + 8);
            auto code = fixed<Hash>(v.substr(40, 32));
            if (!prev || prev->code_hash != code || (flags & 2)) {
                if (code == evmone::state::Account::EMPTY_CODE_HASH)
                    m.code.emplace();
                else
                    expected_code = code;
            }
            v.remove_prefix(72);
        } else {
            if (!prev)
                throw Missing("account update lacks original info");
            m.nonce = prev->nonce;
            m.balance = prev->balance;
        }
        while (!v.empty()) {
            require(v.size() >= 64, "short slot update");
            m.modified_storage.emplace_back(fixed<Bytes32>(v.substr(0, 32)),
                                            fixed<Bytes32>(v.substr(32, 32)));
            if (reads)
                reads->note(addr, &m.modified_storage.back().first);
            v.remove_prefix(64);
        }
    }
    void emit(uint32_t kind, View data) {
        switch (kind) {
        case 0:
            error.assign(reinterpret_cast<const char *>(data.data()), data.size());
            break;
        case 1:
            require(data.size() == 24, "LEVM gas width");
            gas = intx::be::unsafe::load<uint64_t>(data.data());
            out.regular_gas_used = intx::be::unsafe::load<uint64_t>(data.data() + 8);
            out.state_gas_used = intx::be::unsafe::load<uint64_t>(data.data() + 16);
            break;
        case 2:
            out.bal = bytes{data};
            break;
        case 3:
            while (!data.empty()) {
                blobs.push_back(fixed<Hash>(data.substr(0, 32)));
                data.remove_prefix(32);
            }
            break;
        case 4:
            require(!data.empty(), "empty request");
            out.requests.emplace_back(Requests::Type(data.front()), data.substr(1));
            break;
        case 5:
            out.senders += data;
            break;
        case 6:
            out.receipts.emplace_back(data);
            break;
        case 7:
            require(data.size() == sizeof(bloom.bytes), "LEVM bloom width");
            for (size_t i = 0; i < data.size(); ++i)
                bloom.bytes[i] |= data[i];
            break;
        case 8:
            require(data.size() == 32, "LEVM block value");
            out.value = intx::be::unsafe::load<uint256>(data.data());
            break;
        case 9:
            change(data);
            break;
        case 10:
            logs = digest(data);
            break;
        case 11:
            if (updates.modified_accounts.empty())
                throw Missing("orphan code update");
            updates.modified_accounts.back().code = bytes{data};
            break;
        case 12:
        case 13:
            output = bytes{data};
            revert = kind == 13;
            break;
        case 14:
            traces.push_back(Json::parse(data.begin(), data.end()));
            break;
        case 15:
            require(simulation && !data.empty(), "orphan simulated transaction");
            simulation->txs.emplace_back(data);
            break;
        case 16:
            require(simulation && data.size() == 24, "LEVM simulation totals");
            simulation->h.gas_used = intx::be::unsafe::load<uint64_t>(data.data());
            simulation->h.blob_gas_used = intx::be::unsafe::load<uint64_t>(data.data() + 8);
            remaining = intx::be::unsafe::load<uint64_t>(data.data() + 16);
            break;
        case 17: {
            require(simulation && output, "orphan simulation result");
            auto entry = Json::parse(data.begin(), data.end());
            bool ok = !entry.contains("error");
            entry["status"] = ok ? "0x1" : "0x0";
            entry["returnData"] = ok ? hex_data(*output) : "0x";
            if (!ok && entry.at("error").at("code") == 3) {
                entry["error"]["data"] = hex_data(*output);
                entry["error"]["message"] = revert_reason(*output);
            }
            traces.push_back(std::move(entry));
            output.reset();
            break;
        }
        case 18:
            require(simulation && data.size() == 4, "LEVM simulation error code");
            rpc_code = std::bit_cast<int32_t>(intx::be::unsafe::load<uint32_t>(data.data()));
            break;
        case 19:
            require(data.size() == 8, "LEVM estimate gas width");
            gas = intx::be::unsafe::load<uint64_t>(data.data());
            output.emplace();
            break;
        case 20: {
            // Access-list row: one address and zero or more storage keys.
            require(reads && data.size() >= 20 && (data.size() - 20) % 32 == 0,
                    "invalid LEVM access-list row");
            auto &slots = reads->touched[fixed<Address>(data.substr(0, 20))];
            data.remove_prefix(20);
            while (!data.empty()) {
                slots.insert(fixed<Bytes32>(data.substr(0, 32)));
                data.remove_prefix(32);
            }
            break;
        }
        case 21: {
            // Transaction index, status and both EIP-8141 gas dimensions.
            require(frame_checks && data.size() == 25, "invalid LEVM frame receipt");
            auto read_word = [&](size_t n) {
                return intx::be::unsafe::load<uint64_t>(data.data() + n);
            };
            (*frame_checks)[read_word(0)].push_back({data[8], read_word(9), read_word(17)});
            break;
        }
        case 22:
            if (!pool_size || !pool_size->projected || !data.empty())
                throw Missing("unexpected LEVM pool reservation");
            pool_size->committed = *pool_size->projected;
            pool_size->projected.reset();
            break;
        default:
            throw Missing("unknown LEVM output");
        }
    }
    void run(const Block &b, const BlobParams &bp, Mode mode = Mode::Block, std::string_view rpc = {}) {
        auto fetch = [](void *p, uint32_t kind, const uint8_t *key, size_t n, uint8_t *dest,
                        size_t cap) noexcept -> ptrdiff_t {
            auto &c = *static_cast<Context *>(p);
            if (!c.failure)
                try {
                    auto raw = c.read(kind, {key, n});
                    if (raw.size() <= cap)
                        std::copy(raw.begin(), raw.end(), dest);
                    return ptrdiff_t(raw.size());
                } catch (...) {
                    c.failure = std::current_exception();
                }
            return -1;
        };
        auto send = [](void *p, uint32_t kind, const uint8_t *data, size_t n) noexcept {
            auto &c = *static_cast<Context *>(p);
            if (!c.failure)
                try {
                    c.emit(kind, {data, n});
                } catch (...) {
                    c.failure = std::current_exception();
                }
        };
        const Call call{this,
                        fetch,
                        send,
                        b.h.chain_id,
                        bp.target,
                        bp.max,
                        bp.base_fee_update_fraction,
                        DEPOSIT_CONTRACT_ADDRESS,
                        mode,
                        rpc.data(),
                        rpc.size()};
        auto raw = b.encode();
        auto status = bogota_execute(&call, raw.data(), raw.size());
        if (mode == Mode::Trace || mode == Mode::Prefix || mode == Mode::Parity)
            TraceBudget::check();
        if (failure)
            std::rethrow_exception(failure);
        if (status == 1)
            throw Invalid("Bogota: " + error);
        if (status)
            throw Missing("LEVM internal failure: " + error);
        finish_code();
        world.apply(updates);
    }
};
// Apply the same selector counting and precompile options as the native tracer.
void visit_calls(Json &node, Revision revision, Json *selectors, bool include_precompiles = true) {
    auto precompile = [&](const Json &frame) {
        return frame.contains("to") && is_precompile(revision, field<Address>(frame.at("to")));
    };
    if (selectors && !precompile(node)) {
        auto type = str(node.at("type"));
        const auto &input = node.at("input").get_ref<const std::string &>();
        if (!type.starts_with("CREATE") && input.size() >= 10) {
            auto key = input.substr(0, 10) + "-" + std::to_string((input.size() - 10) / 2);
            (*selectors)[key] = selectors->value(key, 0) + 1;
        }
    }
    if (!selectors && node.contains("error") && node.at("error") == "execution reverted" &&
        node.contains("output")) {
        // LEVM's tracer only decodes Error(string). Read at most its two ABI
        // words and the message budget, even if a call reverted with a large blob.
        const std::string_view output = str(node.at("output"));
        auto reason = unpack_revert(unhex(output.substr(0, 2 + 2 * (68 + max_revert_message))));
        if (reason && !reason->empty())
            node["revertReason"] = std::move(*reason);
        else
            node.erase("revertReason");
    }
    if (!node.contains("calls"))
        return;
    auto &children = node.at("calls").get_ref<Json::array_t &>();
    if (!include_precompiles)
        std::erase_if(children, precompile);
    for (auto &child : children)
        visit_calls(child, revision, selectors, include_precompiles);
    if (children.empty())
        node.erase("calls");
}
} // namespace

static_assert(offsetof(FrameInfo, price) == 52 && offsetof(FrameInfo, chain) == 88 &&
              offsetof(FrameInfo, deadline) == 120 && sizeof(FrameInfo) == 128);
extern "C" int32_t bogota_frame(const uint8_t *, size_t, uint64_t, const Bytes32 *, uint8_t,
                                FrameInfo *);
FrameInfo frame_info(View raw, const Header *h, bool admission) {
    FrameInfo info{};
    Bytes32 blob{};
    if (h && h->blob_base_fee)
        blob = intx::be::store<Bytes32>(*h->blob_base_fee);
    auto status = bogota_frame(raw.data(), raw.size(), h ? h->base_fee : 0, &blob, admission, &info);
    if (status == 2)
        throw Missing("frame decoder internal failure");
    require(!status, "invalid frame transaction");
    return info;
}
Json access_bogota(Store &store, History &history, const Header &h, const BlobParams &bp,
                   const Json &input, AccessRecorder &reads) {
    Block block;
    block.h = h;
    Context ctx(store, history, h.state_root);
    ctx.reads = &reads;
    try {
        ctx.run(block, bp, Mode::AccessList, input.dump());
    } catch (const Invalid &e) {
        history.check();
        throw RpcError(-32000, e.what());
    }
    history.check();
    if (ctx.traces.size() != 1)
        throw Missing("no LEVM access list");
    return std::move(ctx.traces.front());
}
std::optional<bytes> simulate_bogota(Store &store, History &history, const Header &h,
                                     const BlobParams &bp, const Json &call, uint64_t *estimate_gas,
                                     bool mandatory) {
    Block b;
    b.h = h;
    Context ctx(store, history, h.state_root);
    try {
        ctx.run(b, bp, estimate_gas ? Mode::Estimate : Mode::Call, call.dump());
    } catch (const Invalid &e) {
        history.check();
        if (mandatory)
            throw RpcError(-32000, e.what());
        return {};
    }
    history.check();
    if (!ctx.output)
        throw Missing("no LEVM simulation output");
    if (ctx.revert) {
        if (mandatory)
            throw RpcError(3, revert_reason(*ctx.output), hex_data(*ctx.output));
        return {};
    }
    if (estimate_gas)
        *estimate_gas = ctx.gas;
    return std::move(ctx.output);
}
std::pair<bytes, Json> simulate_bogota_block(Store &store, History &history, const Hash &root,
                                             Block &block, const BlobParams &bp, Json args, bool strict,
                                             uint64_t &budget, AccessRecorder *reads) {
    auto &calls = args.at("calls");
    require(calls.is_array(), "expected calls");
    for (size_t i = 0; i < calls.size(); ++i) {
        auto &call = calls.at(i);
        require(call.is_object(), "expected call");
        if (!call.contains("to"))
            call["to"] = nullptr;
        if (call.contains("input") && call.contains("data")) {
            require(call.at("input") == call.at("data"), "ambiguous call input");
            call.erase("data");
        }
        require(!call.contains("gasPrice") ||
                    (!call.contains("maxFeePerGas") && !call.contains("maxPriorityFeePerGas")),
                "ambiguous gas price");
        if (call.contains("authorizationList")) {
            auto authorities = bogota_authorizations(call.at("authorizationList"), true);
            if (!authorities.empty())
                args["authorities"][i] = std::move(authorities);
        }
    }
    Context ctx(store, history, root);
    ctx.simulation = &block;
    ctx.reads = reads;
    ctx.traces = Json::array();
    auto count = calls.size();
    args["budget"] = budget;
    args["strict"] = strict;
    try {
        ctx.run(block, bp, Mode::Simulate, args.dump());
    } catch (const Invalid &e) {
        history.check();
        throw RpcError(ctx.rpc_code, e.what());
    }
    history.check();
    auto &out = ctx.out;
    if (ctx.traces.size() != count || block.txs.size() != count || out.receipts.size() != count ||
        out.senders.size() != 20 * count || out.bal.empty() || ctx.remaining > budget)
        throw Missing("incomplete LEVM simulation");
    budget = ctx.remaining;
    auto &h = block.h;
    h.tx_root = ordered_root(block.txs);
    h.withdrawal_root = withdrawal_root(h.withdrawals);
    h.receipt_root = ordered_root(out.receipts);
    h.bloom = ctx.bloom;
    h.bal = digest(out.bal);
    h.requests = calculate_requests_hash(out.requests);
    h.state_root = ctx.world.commit();
    h.hash = digest(h.encode());
    bytes raw;
    for (const auto &receipt : out.receipts) {
        if (receipt.empty())
            throw Missing("empty LEVM receipt");
        if (receipt.front() < 0x80)
            raw += rlp::encode(receipt);
        else
            raw += receipt;
    }
    auto events = receipt_list(block, list(raw), out.senders, {}, !strict);
    for (size_t i = 0; i < count; ++i) {
        auto &entry = ctx.traces[i];
        entry["logs"] = std::move(events[i].at("logs"));
        entry["gasUsed"] = events[i].at("gasUsed");
    }
    return {std::move(out.senders), std::move(ctx.traces)};
}

void replay_bogota_prefix(Store &store, const Hash &root, World &world, History &history, Block &block,
                          size_t count, const BlobParams &bp) {
    block.txs.resize(count);
    Context ctx(store, history, root);
    ctx.run(block, bp, Mode::Prefix, std::to_string(TraceBudget::remaining_ns()));
    history.check();
    world.apply(ctx.updates);
}

// The caller supplies the exact transaction pre-state. Return changes from
// the same LEVM execution that produced the call tree, before advancing a
// private chain of calls. No block finalization or persistent storage writes.
std::pair<Json, StateDiff> trace_bogota_item(Store &store, History &history, const Hash &root,
                                             const Header &h, const BlobParams &bp, View raw, Json call,
                                             const Json *environment,
                                             std::vector<TraceFrameUsage> *checks) {
    Block block;
    block.h = h;
    Json args = {{"options", {{"tracer", "callTracer"}}}, {"maxBytes", TraceBudget::response_limit()}};
    if (environment && !environment->empty())
        args.update(*environment);
    if (!raw.empty()) {
        // Synthetic frame calls use a wire transaction. Preserve the RPC
        // blob fee, including the zero override for a free call.
        if (environment && raw.front() == 6 && h.blob_base_fee)
            args["blobBaseFee"] = qty(*h.blob_base_fee);
        block.txs.emplace_back(raw);
        args["index"] = 0;
    } else {
        if (!call.contains("to"))
            call["to"] = nullptr;
        if (call.contains("input") && call.contains("data")) {
            require(call.at("input") == call.at("data"), "ambiguous call input");
            call.erase("data");
        }
        if (call.contains("authorizationList"))
            bogota_authorizations(call.at("authorizationList"), false);
        args["call"] = std::move(call);
    }
    Context ctx(store, history, root);
    FrameChecks usage;
    if (checks && !raw.empty() && raw.front() == 6) {
        ctx.frame_checks = &usage;
        args["checkFrames"] = true;
    }
    try {
        args["timeoutNanos"] = TraceBudget::remaining_ns();
        ctx.run(block, bp, Mode::Parity, args.dump());
    } catch (const Invalid &e) {
        history.check();
        if (std::string_view(e.what()).find("trace output limit") != std::string_view::npos)
            throw RpcError(-32000, "trace exceeds response budget");
        throw RpcError(-32000, e.what());
    }
    history.check();
    if (ctx.traces.size() != 1)
        throw Missing("incomplete LEVM trace");
    auto &tree = ctx.traces.at(0);
    visit_calls(tree, h.rev, nullptr);
    if (ctx.frame_checks)
        *checks = std::move(usage[0]);
    return {std::move(tree), std::move(ctx.updates)};
}

static Json trace_bogota_impl(Store &store, History &history, const Hash &root, const Block &block,
                              const BlobParams &bp, const Json &opts, const Json *call,
                              std::optional<size_t> index, bool opcode_gas, FrameChecks *requested) {
    require(opts.is_object(), "expected trace options");
    auto tracer = opts.value("tracer", "");
    // LEVM reports a single call tree for a frame transaction. Preserve
    // that tree for callTracer. For flatCallTracer, settle individual frames
    // at the same pre-state and check the result against the original run.
    FrameChecks usage;
    std::optional<World> overlay;
    size_t position = 0;
    auto flat = [&](size_t i, const Json &tree, const Json &config) {
        const auto id = call ? Hash{} : transaction_id(block.txs[i]);
        if (call ? !call->at("call").contains("frames")
                 : block.txs[i].empty() || block.txs[i].front() != 6)
            return flat_trace(block.h, id, i, tree, config);
        TraceBudget::check();
        if (!overlay) {
            overlay.emplace(store, root);
            if (!call) {
                Block prefix;
                prefix.h = block.h;
                prefix.txs.assign(block.txs.begin(), block.txs.begin() + i);
                replay_bogota_prefix(store, root, *overlay, history, prefix, i, bp);
                position = i;
            }
        }
        // Reuse one private overlay across the block. Each intervening
        // transaction advances it once, always with LEVM's state changes.
        while (position < i) {
            TraceBudget::check();
            auto prior = trace_bogota_item(store, history, overlay->checkpoint(), block.h, bp,
                                           block.txs[position++], {}, nullptr);
            overlay->apply(prior.second);
        }
        auto h = block.h;
        bytes envelope;
        if (call)
            envelope = frame_envelope(call->at("call"), h, *overlay, false);
        const View raw = call ? View{envelope} : View{block.txs[i]};
        const auto info = frame_info(raw, &h);
        Transaction tx{};
        tx.to = tx.sender = info.sender;
        tx.gas_limit = int64_t(info.gas);
        TraceExecution request{
            .bogota = true, .frame = raw, .reference = &tree, .frame_usage = usage[i]};
        auto grouped = trace_tx(*overlay, h, history, tx, bp, {{"tracer", "flatCallTracer"}}, false,
                                nullptr, id, i, request);
        return flat_trace(h, id, i, grouped, config);
    };
    if (tracer == "muxTracer") {
        // State, call and opcode observers each start at the same parent.
        auto children = mux_options(opts);
        bool single = call || index;
        auto out = single ? Json::object() : Json::array();
        if (!single)
            for (auto &raw : block.txs)
                out.push_back({{"txHash", hex_data(transaction_id(raw))}, {"result", Json::object()}});
        auto collect = [&](const char *name, Json config, auto &&process) {
            auto options = opts;
            options["tracer"] = name;
            options["tracerConfig"] = std::move(config);
            const bool grouped =
                std::string_view(name) == "callTracer" && children.contains("flatCallTracer");
            auto rows = trace_bogota_impl(store, history, root, block, bp, options, call, index, false,
                                          grouped ? &usage : nullptr);
            // Charge the accumulated result once per pass, including previous children.
            size_t remaining = TraceBudget::response_limit();
            for (size_t i = 0; i < (single ? 1 : block.txs.size()); ++i) {
                TraceBudget::check();
                auto &item = single ? rows : rows.at(i).at("result");
                auto &target = single ? out : out.at(i).at("result");
                process(target, item, index.value_or(i));
                TraceBudget::charge(remaining, target);
            }
        };
        if (children.contains("keccak256PreimageTracer"))
            collect("keccak256PreimageTracer", Json::object(), [](Json &result, Json &row, size_t) {
                result["keccak256PreimageTracer"] = std::move(row);
            });
        if (children.contains("prestateTracer"))
            collect("prestateTracer", children.at("prestateTracer"),
                    [](Json &result, Json &row, size_t) { result["prestateTracer"] = std::move(row); });
        if (children.contains("noopTracer")) {
            if (single)
                out["noopTracer"] = Json::object();
            else
                for (auto &tx : out)
                    tx["result"]["noopTracer"] = Json::object();
        }
        // Even a no-output request executes and validates its transaction.
        if (children.empty() || (children.size() == 1 && children.contains("noopTracer")))
            collect("noopTracer", Json::object(), [](Json &, Json &, size_t) {});
        if (children.contains("callTracer") || children.contains("flatCallTracer") ||
            children.contains("4byteTracer")) {
            auto cfg = children.value("callTracer", Json::object());
            const bool full = children.contains("flatCallTracer") || children.contains("4byteTracer");
            Json capture = full ? Json{{"withLog", cfg.value("withLog", false)}} : cfg;
            collect("callTracer", std::move(capture), [&](Json &result, Json &tree, size_t i) {
                if (children.contains("4byteTracer")) {
                    auto &selectors = result["4byteTracer"] = Json::object();
                    visit_calls(tree, block.h.rev, &selectors);
                }
                if (children.contains("flatCallTracer"))
                    result["flatCallTracer"] = flat(i, tree, children.at("flatCallTracer"));
                if (children.contains("callTracer")) {
                    // LEVM uses numeric log positions and counts precompiles
                    // before the optional callTracer display filter.
                    if (full && cfg.value("onlyTopCall", false)) {
                        tree.erase("calls");
                        if (tree.contains("logs"))
                            for (auto &log : tree.at("logs"))
                                log["position"] = 0u;
                    } else if (full && !cfg.value("includePrecompiles", true))
                        visit_calls(tree, block.h.rev, nullptr, false);
                    result["callTracer"] = std::move(tree);
                }
            });
        }
        return out;
    }
    auto config = opts.value("tracerConfig", Json::object());
    if (tracer == "keccak256PreimageTracer" && config.is_null())
        config = Json::object();
    require(config.is_object(), "expected tracer config");
    for (auto name : {"onlyTopCall", "withLog", "includeEmpty", "diffMode", "disableStorage",
                      "disableCode", "includePrecompiles", "convertParityErrors"})
        if (config.contains(name))
            require(config.at(name).is_boolean(), "expected boolean tracer option");
    Json args = call ? *call : Json::object();
    args["options"] = opts;
    for (auto name : {"stateOverrides", "blockOverrides", "txIndex"})
        args["options"].erase(name);
    const bool named_opcode = tracer == "opcodeTracer";
    if (opcode_gas) {
        // Share evm2's pre-handler charge with LEVM for instructions
        // rejected before the handler can debit their static cost.
        std::array<uint16_t, 256> prices;
        for (size_t op = 0; op < prices.size(); ++op)
            prices[op] = OpcodeGas::precharge(block.h.rev, uint8_t(op));
        args["opcodeGas"] = prices;
    } else
        args.erase("opcodeGas");
    if (opcode_gas || tracer == "keccak256PreimageTracer")
        args["maxBytes"] = TraceBudget::response_limit();
    else if (tracer.empty() || named_opcode)
        args["options"] = opcode_options(opts);
    else if (tracer == "flatCallTracer" || tracer == "4byteTracer") {
        args["options"]["tracer"] = "callTracer";
        args["options"]["tracerConfig"] = Json::object();
    } else if (tracer == "prestateTracer") {
        require(!config.value("diffMode", false) || !config.value("includeEmpty", false),
                "cannot use diffMode with includeEmpty");
    } else if (tracer != "callTracer" && tracer != "noopTracer" && !tracer.empty())
        throw RpcError(-32000, "unsupported Bogota tracer");
    if (index)
        args["index"] = *index;
    Context ctx(store, history, root);
    ctx.frame_checks = tracer == "flatCallTracer" ? &usage : requested;
    args["checkFrames"] = ctx.frame_checks != nullptr;
    try {
        ctx.traces = Json::array();
        args["timeoutNanos"] = TraceBudget::remaining_ns();
        ctx.run(block, bp, Mode::Trace, args.dump());
    } catch (const Invalid &e) {
        history.check();
        if (std::string_view(e.what()).find("trace output limit") != std::string_view::npos)
            throw RpcError(-32000, "trace exceeds response budget");
        throw RpcError(-32000, e.what());
    }
    history.check();
    if (ctx.traces.size() != (call || index ? 1 : block.txs.size()))
        throw Missing("incomplete LEVM traces");
    auto remaining = TraceBudget::response_limit();
    for (size_t i = 0; i < ctx.traces.size(); ++i) {
        TraceBudget::check();
        auto &item = ctx.traces[i];
        auto id = call ? Hash{} : transaction_id(block.txs[index.value_or(i)]);
        if (opcode_gas) {
            OpcodeGas totals;
            for (const auto &row : item)
                totals.add(row.at(0).get<uint8_t>(), row.at(2).get<uint64_t>(),
                           row.at(1).get<uint64_t>());
            if (index)
                return totals.rows();
            item = OpcodeGas::transaction(id, totals.rows());
            TraceBudget::charge(remaining, item);
            continue;
        }
        if (tracer == "4byteTracer") {
            auto selectors = Json::object();
            visit_calls(item, block.h.rev, &selectors);
            item = std::move(selectors);
        } else if (tracer == "callTracer")
            visit_calls(item, block.h.rev, nullptr, config.value("includePrecompiles", true));
        else if (tracer == "flatCallTracer")
            item = flat(index.value_or(i), item, config);
        if (tracer.empty() || named_opcode) {
            const bool hide_stack = !named_opcode && opts.value("disableStack", false);
            for (auto &step : item.at("structLogs")) {
                if (hide_stack)
                    step.erase("stack");
                // Pinned LEVM executes the frame instructions, but its JSON
                // logger lacks names for some of the Bogota opcodes.
                auto &op = step.at("op").get_ref<std::string &>();
                if (op.starts_with("opcode 0x") && op.ends_with(" not defined")) {
                    uint8_t byte = 0;
                    auto [end, err] = std::from_chars(op.data() + 9, op.data() + op.size(), byte, 16);
                    if (err == std::errc{} && end == op.data() + 11)
                        if (auto name = bogota_opcode(byte))
                            op = name;
                }
            }
        }
        if (tracer == "prestateTracer") {
            auto filter = [&](Json &map) {
                for (auto &account : map) {
                    if (config.value("disableCode", false))
                        account.erase("code");
                    if (config.value("disableStorage", false))
                        account.erase("storage");
                }
            };
            if (config.value("diffMode", false)) {
                filter(item.at("pre"));
                filter(item.at("post"));
            } else
                filter(item);
        }
        if (call || index)
            return std::move(item);
        item = Json{{"txHash", hex_data(id)}, {"result", std::move(item)}};
    }
    return std::move(ctx.traces);
}
Json trace_bogota(Store &store, History &history, const Hash &root, const Block &block,
                  const BlobParams &bp, const Json &opts, const Json *call, std::optional<size_t> index,
                  bool opcode_gas) {
    return trace_bogota_impl(store, history, root, block, bp, opts, call, index, opcode_gas, nullptr);
}
void validate_frame(Store &store, History &history, const Header &h, const BlobParams &bp,
                    const bytes &raw) {
    FrameInfo info{};
    try {
        info = frame_info(raw, &h, true);
    } catch (const Invalid &) {
        // The pinned LEVM prefix parser expects VERIFY immediately after
        // expiry. Keep its static checks and use native prefix simulation
        // only for EIP-7997 deployment. Block execution stays on LEVM.
        frame_info(raw, &h);
        return validate_native_prefix(store, history, h, raw, true);
    }
    const auto limit = uint64_t(h.gas_limit);
    require(info.chain == h.chain_id && (info.gas <= limit || frame_fits_pool_gas(raw, limit)),
            "frame chain or gas limit");
    // Run prefix execution on a disposable view. The caller separately
    // checks the blob wrapper against the signed versioned hashes.
    Context ctx(store, history, h.state_root);
    Block b;
    b.h = h;
    b.txs.push_back(raw);
    try {
        ctx.run(b, bp, Mode::Pool);
    } catch (const Invalid &) {
        history.check();
        throw;
    }
    history.check();
}
bool reselect_bogota_pool(Store &store, History &history, const Hash &root, Block &b,
                          const BlobParams &bp, ProposalReserve &reserve) {
    // Preserve pool order even when a deferred entry precedes a smaller bid
    // that fit. Keep the original bounded candidate intact for the fallback.
    Block expanded;
    if (!reserve.entries.empty()) {
        expanded.h = b.h;
        expanded.txs.reserve(b.txs.size() + reserve.entries.size());
        size_t next = 0;
        for (auto &[before, raw] : reserve.entries) {
            while (next < before)
                expanded.txs.push_back(b.txs.at(next++));
            expanded.txs.push_back(std::move(raw));
        }
        while (next < b.txs.size())
            expanded.txs.push_back(b.txs[next++]);
    }
    auto &candidate = reserve.entries.empty() ? b : expanded;
    PoolSize size{candidate, ProposalSize{b.h}, {}};
    Context ctx(store, history, root);
    ctx.pool_size = &size;
    try {
        ctx.run(candidate, bp, Mode::Reselect);
    } catch (const Invalid &) {
        history.check();
        return false;
    }
    history.check();
    auto &txs = candidate.txs;
    if (!ctx.output || ctx.output->size() != txs.size())
        throw Missing("incomplete LEVM pool selection");
    size_t kept = 0;
    for (size_t i = 0; i < txs.size(); ++i) {
        if (!(*ctx.output)[i])
            continue;
        if ((*ctx.output)[i] != 1)
            throw Missing("invalid LEVM pool selection");
        if (kept != i)
            txs[kept] = std::move(txs[i]);
        ++kept;
    }
    if (kept == txs.size())
        return false;
    txs.resize(kept);
    if (&candidate != &b)
        b.txs = std::move(txs);
    return true;
}
Result execute_bogota(Store &s, History &history, const Header &parent, Block &b, const Chain &c,
                      unsigned jobs, bool build, StatelessRoots *computed,
                      const EnginePayload *decoded, std::unordered_set<Address> *changed) {
    auto &h = b.h;
    auto bp = c.at(h.timestamp).blob;
    Context ctx(s, history, parent.state_root);
    if (!build && !EnginePayload::owns(decoded, b)) {
        require(h.tx_root == ordered_root(b.txs), "transactions root");
        require(h.withdrawal_root == withdrawal_root(h.withdrawals), "withdrawals root");
    }
    if (build)
        h.blob_gas_used = 0;
    ctx.run(b, bp);
    history.check();
    auto &result = ctx.out;
    if (result.receipts.size() != b.txs.size() || result.senders.size() != 20 * b.txs.size() ||
        result.bal.empty())
        throw Missing("incomplete LEVM output");
    if (b.expected_blobs)
        require(*b.expected_blobs == ctx.blobs, "blob versioned hashes");
    auto blob_gas = ctx.blobs.size() * uint64_t{131072};
    require(ctx.blobs.size() <= bp.max, "blob limit");
    if (changed)
        ctx.world.collect_changed(*changed);
    auto root = ctx.world.commit(jobs);
    auto receipts = ordered_root(result.receipts);
    auto requests = calculate_requests_hash(result.requests);
    auto bal = digest(result.bal);
    if (build) {
        h.tx_root = ordered_root(b.txs);
        h.withdrawal_root = withdrawal_root(h.withdrawals);
        h.state_root = root;
        h.receipt_root = receipts;
        h.bloom = ctx.bloom;
        h.blob_gas_used = blob_gas;
        h.gas_used = ctx.gas;
        h.requests = requests;
        h.bal = bal;
        h.hash = digest(h.encode());
        validate_header(h, parent, c);
        require(b.encoded_size() <= 8388608, "block too large");
    } else {
        require(ctx.gas == uint64_t(h.gas_used), "gas used mismatch");
        require(blob_gas == h.blob_gas_used, "blob gas mismatch");
        require(View(ctx.bloom) == View(h.bloom), "logs bloom mismatch");
        if (!computed)
            require(receipts == h.receipt_root, "receipts root");
        require(requests == h.requests, "requests");
        require(bal == h.bal, "block access list");
        if (computed)
            *computed = {root, receipts};
        else
            require(root == h.state_root, "state root");
    }
    return std::move(result);
}

void bogota_state_case(Store &store, BlockHashes &history, const Hash &root, Block &b,
                       const BlobParams &bp, const Json &expected) {
    Context ctx(store, history, root);
    bool accepted = true;
    try {
        ctx.run(b, bp, Mode::StateTest);
    } catch (const Invalid &) {
        if (!expected.contains("expectException"))
            throw;
        accepted = false;
    }
    require(accepted != expected.contains("expectException"),
            "unexpected state transaction acceptance");
    require(ctx.world.commit() == field<Hash>(expected.at("hash")), "state test root mismatch");
    require(ctx.logs == field<Hash>(expected.at("logs")), "state test log hash mismatch");
}
} // namespace eth
