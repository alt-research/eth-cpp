#include "trace.hpp"
#include "rpc_fields.hpp"
#include "bogota.hpp"
#include "frame.hpp"
#include "orbit_evm.hpp"
#include "interpreter.hpp"
#include <test/state/system_contracts.hpp>
#include <test/state/bal.hpp>
#include <test/state/errors.hpp>
#include <test/state/precompiles.hpp>
#include <evmone/create_address.hpp>
#include <cstdlib>

namespace evmone::state {
// Generated alongside the pinned validator in cmake/Dependencies.cmake.
decltype(validate_transaction) validate_relaxed_call;
} // namespace evmone::state

namespace eth {
uint64_t rpc_gas_budget() {
    static const auto limit = []() -> uint64_t {
        auto value = std::getenv("ETHCPP_RPC_GAS_CAP");
        if (!value)
            return 50000000;
        auto cap = u64(std::string{value});
        require(cap > 0 && cap <= INT64_MAX, "invalid ETHCPP_RPC_GAS_CAP");
        return cap;
    }();
    return limit;
}
// Ethrex's AccountOverrideVisitor follows Geth's ASCII case-insensitive
// field matching. Only fold account fields, never addresses or slot keys.
void normalize_account_overrides(Json &items) {
    require(items.is_object(), "expected account overrides");
    for (auto &account : items) {
        require(account.is_object(), "expected account override");
        auto &fields = account.get_ref<Json::object_t &>();
        for (auto it = fields.begin(); it != fields.end();) {
            const auto &key = it->first;
            if (key == "balance" || key == "nonce" || key == "code" || key == "state" ||
                key == "stateDiff" || key == "movePrecompileToAddress") {
                ++it;
                continue;
            }
            require(key.size() <= 64, "unknown state override");
            auto name = key;
            for (auto &ch : name)
                if (ch >= 'A' && ch <= 'Z')
                    ch = char(ch + 'a' - 'A');
            if (name == "statediff")
                name = "stateDiff";
            else if (name == "moveprecompiletoaddress")
                name = "movePrecompileToAddress";
            else if (name != "balance" && name != "nonce" && name != "code" && name != "state")
                throw Invalid("unknown field " + Json(key).dump() + " in state override");
            auto field = fields.extract(it++);
            field.key() = std::move(name);
            require(fields.insert(std::move(field)).inserted, "duplicate state override field");
        }
    }
}

// Apply state changes separately from precompile dispatch. A move alone
// changes the VM's address table without creating an account in the trie.
static void apply_account_overrides(World &state, Revision rev, Json &items,
                                    SimulationHashes &hashes, Json *dispatch) {
    normalize_account_overrides(items);
    std::map<Address, std::optional<Address>> overrides;
    for (auto it = items.begin(); it != items.end();) {
        const auto source = fixed<Address>(unhex(it.key()));
        auto [entry, inserted] = overrides.try_emplace(source);
        require(inserted, "duplicate override address");
        if (it->contains("movePrecompileToAddress")) {
            entry->second = field<Address>(it->at("movePrecompileToAddress"));
            it->erase("movePrecompileToAddress");
        }
        if (it->is_object() && it->empty())
            it = items.erase(it);
        else
            ++it;
    }
    // Use numeric address order, as in Geth. A later source can replace an
    // earlier move to the same destination, including another precompile.
    for (const auto &[source, destination] : overrides) {
        const bool active = is_precompile(rev, source);
        if (destination && (!active || overrides.contains(*destination)))
            throw RpcError(-32000, "invalid precompile override");
        if (!active)
            continue;
        if (dispatch) {
            // LEVM validates sources again against its own fork table.
            auto &move = (*dispatch)[hex_data(source)];
            if (destination)
                move = hex_data(*destination);
        }
        // Access-list filtering follows the same effective precompile
        // table as execution, including moves handled inside LEVM.
        hashes.overrides[source] = {};
        if (destination)
            hashes.overrides[*destination] = source;
    }
    state.overrides(items);
}

void override_accounts(World &state, Revision rev, Json items, SimulationHashes &hashes,
                       Json *dispatch) {
    apply_account_overrides(state, rev, items, hashes, dispatch);
}

namespace {
using R = Revision;
constexpr uint64_t max_blocks = 256;
constexpr size_t max_calls_per_block = 5000;
constexpr size_t max_total_calls = 10000;

// Match Geth and Ethrex before resolving the base state, especially when
// "pending" would require building an entire block. The gas cap applies
// separately during execution, and the height check below also counts gaps.
void check_simulation_limits(const Json &options, const Json &blocks) {
    for (const auto &[key, value] : options.items()) {
        if (key == "blockStateCalls")
            continue;
        require(key == "validation" || key == "traceTransfers" || key == "returnFullTransactions" ||
                    key == "returnTrieLog",
                "unknown simulation option");
        require(value.is_boolean(), "expected boolean simulation option");
    }
    require(blocks.is_array() && !blocks.empty(), "empty input");
    if (blocks.size() > max_blocks)
        throw RpcError(-38026, "too many blocks");
    size_t total = 0;
    for (const auto &item : blocks) {
        require(item.is_object(), "expected block options");
        for (const auto &[key, value] : item.items()) {
            if (key == "calls")
                continue;
            require(key == "blockOverrides" || key == "stateOverrides", "unknown block state option");
            require(value.is_object() || value.is_null(), "expected overrides object or null");
        }
        const auto calls = item.find("calls");
        if (calls == item.end())
            continue;
        require(calls->is_array(), "expected calls");
        if (calls->size() > max_calls_per_block)
            throw RpcError(-38026, "too many calls in block: " + std::to_string(calls->size()) +
                                       " > " + std::to_string(max_calls_per_block));
        total += calls->size();
        if (total > max_total_calls)
            throw RpcError(-38026, "too many calls: " + std::to_string(total) + " > " +
                                       std::to_string(max_total_calls));
    }
}

// Ethrex's BlockOverrideSet recognizes Geth and Alloy spellings. Resolve
// aliases before computing number gaps and choosing the child's fork.
Json simulation_overrides(const Json &item) {
    const auto source = item.find("blockOverrides");
    if (source == item.end() || source->is_null())
        return Json::object();
    return call_block_fields(*source, true);
}

bool frame_fields(const Json &call) {
    return call.contains("frames") || call.contains("maxFee") ||
           (call.contains("nonceKeys") && !call.at("nonceKeys").empty()) ||
           (call.contains("type") && u64(call.at("type")) == 6);
}

void validate_simulation_calls(const Json &calls, const Rules &rules) {
    for (const auto &call : calls) {
        require(call.is_object(), "expected call");
        validate_transaction_fields(call, TransactionSchema::Simulation);
        // EIP-8141 uses a total fee budget and per-frame targets.
        if (rules.bogota && frame_fields(call)) {
            // EIP-8141 bounds both fee fields to uint128. Nonce UINT64_MAX
            // is already out of range, independent of the sender's state.
            if (call.contains("nonce") && u64(call.at("nonce")) == UINT64_MAX)
                throw RpcError(-38011, "frame nonce too high");
            require(!call.contains("nonceKeys") || call.at("nonceKeys").empty(),
                    "frame nonce keys must be empty");
            const auto frames = call.find("frames");
            require(frames != call.end() && frames->is_array() && !frames->empty() &&
                        frames->size() <= 64,
                    "invalid frame count");
            bool proofs = true;
            for (const auto &frame : *frames) {
                const auto mode = u64(frame.at("mode"));
                const auto flags = u64(frame.at("flags"));
                require(mode <= 3 && flags <= 7, "invalid frame mode or flags");
                // Proof frames form an unflagged prefix of the frame list.
                if (mode == 3)
                    require(proofs && !flags, "invalid proof frame");
                else
                    proofs = false;
            }
            for (auto name : {"maxFee", "maxPriorityFeePerGas"})
                if (auto value = call.find(name); value != call.end())
                    require(!(quantity(*value) >> 128), "frame fee exceeds uint128");
            if (const auto blobs = call.find("blobVersionedHashes"); blobs != call.end())
                require(blobs->size() <= MAX_TX_BLOB_COUNT, "too many frame blobs");
            continue;
        }
        // Match Geth's CallDefaults and preCheck. An omitted cap is zero,
        // and the tip is checked before the block base fee.
        if (const auto tip = call.find("maxPriorityFeePerGas");
            rules.rev >= R::LONDON && tip != call.end() && !call.contains("gasPrice")) {
            const auto cap = call.find("maxFeePerGas");
            require(quantity(*tip) <= (cap == call.end() ? uint256{} : quantity(*cap)),
                    "priority fee exceeds max fee");
        }
        // Relaxing execution checks does not change the unsigned envelope.
        const auto blobs = call.find("blobVersionedHashes");
        if (rules.rev >= R::CANCUN && blobs != call.end() && !blobs->empty()) {
            require(!call.contains("authorizationList"), "authorization list with blobs");
            require(call.contains("to") && !call.at("to").is_null(),
                    "blob transaction without recipient");
            // EIP-7594 limits a transaction independently of the block's
            // blob allowance. GenericCallTransaction already checked hash32.
            require(rules.rev < R::OSAKA || blobs->size() <= MAX_TX_BLOB_COUNT,
                    "too many blobs in transaction");
            for (const auto &hash : *blobs)
                require(str(hash).starts_with("0x01"), "unsupported blob hash version");
        }
        if (const auto auth = call.find("authorizationList");
            rules.rev >= R::PRAGUE && auth != call.end()) {
            require(call.contains("to") && !call.at("to").is_null(),
                    "set-code transaction without recipient");
            require(auth->is_array() && !auth->empty(), "expected a nonempty authorization list");
        }
    }
}

// Before EIP-7708, eth_simulateV1 can expose value movements as synthetic
// events. Record their positions relative to ordinary logs without changing
// the receipts, bloom, gas or state that determine the simulated block hash.
class Transfers {
    struct Event {
        size_t before;
        Address from, to;
        uint256 value;
    };
    std::vector<Event> events;
    size_t ordinary = 0;
    std::exception_ptr error;
    VM &vm;
    decltype(VM::execute) previous;
    evmc_host_interface original{};
    evmc_address code_account{};
    static inline thread_local Transfers *active = nullptr;

    void add(Address from, Address to, uint256 value) noexcept {
        if (value == 0 || error)
            return;
        try {
            events.push_back({ordinary, from, to, value});
        } catch (...) {
            error = std::current_exception();
        }
    }
    static size_t copy_code(evmc_host_context *ctx, const evmc_address *addr, size_t offset,
                            uint8_t *buffer, size_t size) noexcept {
        // evmone resolves EIP-7702 by reading the target's code immediately
        // before dispatch. Preserve that address without another state read.
        active->code_account = *addr;
        return active->original.copy_code(ctx, addr, offset, buffer, size);
    }
    static evmc_result call(evmc_host_context *ctx, const evmc_message *m) noexcept {
        auto &t = *active;
        const auto start = t.events.size(), logs = t.ordinary;
        if (m->kind != EVMC_DELEGATECALL) {
            // CALLCODE keeps the caller as recipient. Its synthetic event
            // names the opcode target, even if that account delegates.
            auto target = m->recipient;
            if (m->kind == EVMC_CALLCODE)
                target = (m->flags & EVMC_DELEGATED) ? t.code_account : m->code_address;
            t.add(to_address(m->sender), to_address(target),
                  intx::be::unsafe::load<uint256>(m->value.bytes));
        }
        auto r = t.original.call(ctx, m);
        if (r.status_code != EVMC_SUCCESS) {
            t.events.resize(start);
            t.ordinary = logs;
        }
        return r;
    }
    static void emit(evmc_host_context *ctx, const evmc_address *addr, const uint8_t *data, size_t size,
                     const evmc_bytes32 topics[], size_t count) noexcept {
        ++active->ordinary;
        active->original.emit_log(ctx, addr, data, size, topics, count);
    }
    static bool destruct(evmc_host_context *ctx, const evmc_address *addr,
                         const evmc_address *beneficiary) noexcept {
        auto &t = *active;
        auto balance = t.original.get_balance(ctx, addr);
        t.add(to_address(*addr), to_address(*beneficiary),
              intx::be::unsafe::load<uint256>(balance.bytes));
        return t.original.selfdestruct(ctx, addr, beneficiary);
    }
    static evmc_result run(evmc_vm *vm, VMContext &context, const evmc_host_interface *host,
                           evmc_host_context *ctx, Revision rev, const evmc_message *m,
                           const uint8_t *code, size_t size) noexcept {
        auto proxy = *host;
        active->original = *host;
        proxy.copy_code = copy_code;
        proxy.call = call;
        proxy.emit_log = emit;
        proxy.selfdestruct = destruct;
        return active->previous(vm, context, &proxy, ctx, rev, m, code, size);
    }

  public:
    Transfers(VM &machine, const Transaction &tx) : vm(machine), previous(vm.execute) {
        if (tx.value)
            add(tx.sender, tx.to ? *tx.to : compute_create_address(tx.sender, tx.nonce), tx.value);
        active = this;
        vm.execute = run;
    }
    Transfers(const Transfers &) = delete;
    ~Transfers() {
        vm.execute = previous;
        active = nullptr;
    }
    const auto &logs() const {
        if (error)
            std::rethrow_exception(error);
        return events;
    }
};
Json log_entries(const TransactionReceipt &receipt, const Header &h, Hash tx, size_t offset,
                 const std::optional<Transfers> &transfers) {
    auto logs = Json::array();
    auto append = [&](const Log &l) {
        auto topics = Json::array();
        for (auto &t : l.topics)
            topics.push_back(hex_data(t));
        logs.push_back({{"address", hex_data(l.addr)},
                        {"topics", std::move(topics)},
                        {"data", hex_data(l.data)},
                        {"blockNumber", qty(h.number)},
                        {"blockTimestamp", qty(uint64_t(h.timestamp))},
                        {"transactionHash", hex_data(tx)},
                        {"transactionIndex", qty(offset)},
                        {"logIndex", qty(logs.size())},
                        {"removed", false}});
    };
    size_t pos = 0;
    if (transfers && receipt.status == EVMC_SUCCESS) {
        constexpr auto topic =
            0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef_bytes32;
        for (auto &event : transfers->logs()) {
            while (pos < event.before)
                append(receipt.logs.at(pos++));
            append(Log{0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee_address,
                       bytes{intx::be::store<evmc::uint256be>(event.value)},
                       {topic, pad_to_bytes32(event.from), pad_to_bytes32(event.to)}});
        }
    }
    while (pos < receipt.logs.size())
        append(receipt.logs[pos++]);
    return logs;
}
// Besu's BonsaiTrieLogFactory encodes one list per address, ordered by
// address, and one tuple per accessed slot, ordered by hashed storage key.
// Values come from the block's boundary roots, including state overrides.
bytes bonsai_log(Store &store, const Header &parent, const Header &h, AccessRecorder &reads) {
    if (reads.failure)
        std::rethrow_exception(reads.failure);
    const bytes nil{0x80};
    auto account = [&](const std::optional<Record> &r) {
        return r ? rlp::encode_tuple(r->info.nonce, r->info.balance, r->storage, r->info.code_hash)
                 : nil;
    };
    auto code_hash = [](const std::optional<Record> &r) {
        return r ? r->info.code_hash : evmone::state::Account::EMPTY_CODE_HASH;
    };
    auto code = [&](const Hash &hash) {
        return hash == evmone::state::Account::EMPTY_CODE_HASH ? nil : rlp::encode(store.get(hash));
    };
    auto value = [&](const std::optional<Record> &r, const Bytes32 &key) {
        return r ? intx::be::load<uint256>(read_slot(store, r->storage, key)) : uint256{};
    };
    bytes body = rlp::encode(h.hash);
    for (auto &[addr, keys] : reads.touched) {
        auto old = read_account(store, parent.state_root, addr);
        auto now = read_account(store, h.state_root, addr);
        if (!old && !now)
            continue;
        auto entry = rlp::encode(addr);
        entry += list(account(old) + account(now) + nil);
        auto before = code_hash(old), after = code_hash(now);
        if (before == after)
            entry += nil;
        else
            entry += list(code(before) + code(after) +
                          (after == evmone::state::Account::EMPTY_CODE_HASH ? bytes{1} : nil));
        if (keys.empty())
            entry += nil;
        else {
            std::map<Hash, Bytes32> sorted;
            for (auto &key : keys)
                sorted.emplace(keccak256(key.bytes), key);
            bytes storage;
            for (auto &[hash, key] : sorted)
                storage += rlp::encode_tuple(hash, value(old, key), value(now, key), uint64_t{0});
            entry += list(storage);
        }
        body += list(entry);
        if (body.size() > (16u << 20))
            throw RpcError(-32000, "simulation trie log exceeds response limit");
    }
    return list(body);
}
// eth_simulateV1 skips the EOA check even with validation enabled. Only
// validation sees a sender without code. The EVM uses the unmodified view.
class CallView final : public StateView {
    World &base;
    Address sender;

  public:
    CallView(World &w, Address a) : base(w), sender(a) {}
    std::optional<Account> get_account(const Address &a) const noexcept override {
        auto acc = base.get_account(a);
        if (a == sender && acc)
            acc->code_hash = evmone::state::Account::EMPTY_CODE_HASH;
        return acc;
    }
    bytes get_account_code(const Address &a) const noexcept override {
        return base.get_account_code(a);
    }
    Bytes32 get_storage(const Address &a, const Bytes32 &k) const noexcept override {
        return base.get_storage(a, k);
    }
};
int simulation_error_code(const std::error_code &error) {
    using namespace evmone::state;
    if (error.category() != evmone_category())
        return -32000;
    switch (error.value()) {
    case NONCE_TOO_LOW:
        return -38010;
    case NONCE_TOO_HIGH:
        return -38011;
    case NONCE_IS_MAX:
        return -32603;
    case INSUFFICIENT_MAX_FEE_PER_GAS:
    case INSUFFICIENT_MAX_FEE_PER_BLOB_GAS:
        return -38012;
    case INTRINSIC_GAS_TOO_LOW:
        return -38013;
    case INSUFFICIENT_ACCOUNT_FUNDS:
        return -38014;
    case GAS_ALLOWANCE_EXCEEDED:
        return -38015;
    case INITCODE_SIZE_EXCEEDED:
        return -38025;
    default:
        return -32000;
    }
}
} // namespace
Json Node::simulate_blocks(const Json &args) {
    require(!args.empty() && args.size() <= 2 && args.at(0).is_object(),
            "expected options and an optional block tag");
    const auto &options = args.at(0);
    const auto &blocks = options.at("blockStateCalls");
    check_simulation_limits(options, blocks);
    const bool strict = options.value("validation", false);
    const bool full = options.value("returnFullTransactions", false);
    const bool trace_transfers = options.value("traceTransfers", false);
    const bool trie_log = options.value("returnTrieLog", false);
    const bool pending = args.size() > 1 && args[1] == "pending";
    auto id = pending || args.size() == 1 || args.at(1).is_null() ? db.tag("latest")
                                                                  : resolve_tag(args.at(1));
    if (!db.has(id)) {
        // EIP-1898 distinguishes an unknown hash from a noncanonical block.
        // Keep the simulation-specific error for future block numbers.
        if (args.size() > 1 && args[1].is_object() && args[1].contains("blockHash"))
            throw RpcError(-32001, "Unknown block");
        throw RpcError(-32000, "header not found");
    }
    auto parent = db.header(id);
    require_retained_state(parent);
    auto history = db.history(parent);
    auto store = db.state();
    if (pending) {
        auto sample = pending_block();
        parent = std::move(sample.block.h);
        store = std::move(sample.store);
        // The sample is outside the database. Keep lazy ancestry rooted at
        // the persisted head and supply the child hash directly.
        history.hashes.emplace(parent.number, parent.hash);
    }
    auto &[vm, context] = interpreter();
    uint64_t budget = rpc_gas_budget();
    auto start = uint64_t(parent.number);
    auto number = start, timestamp = uint64_t(parent.timestamp);
    struct Input {
        const Json *item;
        uint64_t time;
        Json overrides;
    };
    std::vector<Input> chain;
    // Validate ordering, including all gap blocks, before any state access.
    for (const auto &item : blocks) {
        auto overrides = simulation_overrides(item);
        auto target = overrides.contains("number") ? u64(overrides.at("number")) : number + 1;
        if (target <= number)
            throw RpcError(-38020, "Block number is invalid. Trying to add a call at block number " +
                                       std::to_string(target) + ", while current block number is " +
                                       std::to_string(number) + ".");
        if (target - start > max_blocks || target > INT64_MAX)
            throw RpcError(-38026, "Block number " + std::to_string(target) + " exceeds the limit of " +
                                       std::to_string(start + max_blocks) +
                                       " (header: " + std::to_string(start) +
                                       " + MAX_BLOCK_CALL_SIZE: " + std::to_string(max_blocks) + ")");
        while (number < target) {
            const bool specified = number + 1 == target && overrides.contains("time");
            if (!specified && timestamp > UINT64_MAX - 12)
                throw RpcError(-38021, "timestamp overflow");
            auto t = specified ? u64(overrides.at("time")) : timestamp + 12;
            if (t <= timestamp)
                throw RpcError(-38021, "block timestamps must increase");
            ++number;
            chain.push_back({number == target ? &item : nullptr, t,
                             number == target ? std::move(overrides) : Json{}});
            timestamp = t;
        }
        // Validate against the selected child's fork, including explicit
        // times and number gaps, before either backend runs the first call.
        if (auto calls = item.find("calls"); calls != item.end())
            validate_simulation_calls(*calls, db.chain.at(timestamp));
    }
    auto out = Json::array();
    const Json empty = Json::object();
    size_t bytes_left = 32u << 20;
    for (auto &[input, t, overrides] : chain) {
        const auto &row = input ? *input : empty;
        Block block;
        auto &h = block.h;
        h.chain_id = db.chain.id;
        h.number = parent.number + 1;
        h.parent_hash = parent.hash;
        h.parent_timestamp = parent.timestamp;
        h.timestamp = std::bit_cast<int64_t>(t);
        auto rules = db.chain.at(t);
        h.rev = db.chain.revision(t, h.number);
        h.gas_limit = parent.gas_limit;
        h.coinbase = parent.coinbase;
        h.difficulty = h.rev < R::PARIS ? parent.difficulty : 0;
        if (h.rev >= R::LONDON && strict)
            h.base_fee = parent.rev < R::LONDON
                             ? 1000000000
                             : calc_base_fee(parent.gas_limit, parent.gas_used, parent.base_fee);
        if (h.rev >= R::CANCUN) {
            auto ex = parent.excess_blob_gas.value_or(0);
            h.excess_blob_gas =
                calc_excess_blob_gas(h.rev, rules.blob, parent.blob_gas_used.value_or(0), ex,
                                     parent.base_fee, compute_blob_gas_price(rules.blob, ex));
            h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
            h.blob_gas_used = 0;
            h.parent_beacon_block_root = Hash{};
        }
        if (h.rev >= R::AMSTERDAM) {
            // A simulation starting before Amsterdam has no slot to advance.
            // Keep it absent in the VM, header RLP and JSON for every child.
            if (parent.slot_number)
                h.slot_number = *parent.slot_number + 1;
            else
                h.pre_slot_header = true;
        }
        if (!overrides.empty()) {
            overrides.erase("time");
            overrides.erase("number");
            if (overrides.contains("beaconRoot")) {
                h.parent_beacon_block_root = field<Hash>(overrides.at("beaconRoot"));
                overrides.erase("beaconRoot");
            }
            if (overrides.contains("withdrawals")) {
                require(h.rev >= R::SHANGHAI && overrides.at("withdrawals").is_array(),
                        "invalid withdrawals");
                for (auto &w : overrides.at("withdrawals"))
                    h.withdrawals.push_back({u64(w.at("index")), u64(w.at("validatorIndex")),
                                             field<Address>(w.at("address")), u64(w.at("amount"))});
                overrides.erase("withdrawals");
            }
            override_block(h, overrides);
            require(uint64_t(h.timestamp) == t && h.number == parent.number + 1,
                    "inconsistent block overrides");
        }
        SimulationHashes hashes(history);
        hashes.base_fee = h.base_fee;
        World scratch(store, parent.state_root);
        Json *moves = nullptr;
#ifdef ETHCPP_BOGOTA
        // Match Engine execution. The LEVM pin always calls devnet 1's
        // EIP-8483 queues. Earlier deployments use different addresses.
        const bool use_levm = rules.bogota && !db.chain.legacy_queues;
        Json dispatch;
        if (use_levm)
            moves = &dispatch;
#endif
        const bool has_state = row.contains("stateOverrides") && !row.at("stateOverrides").is_null();
        Json logged_overrides;
        if (has_state) {
            auto items = row.at("stateOverrides");
            apply_account_overrides(scratch, h.rev, items, hashes, moves);
            if (trie_log)
                logged_overrides = std::move(items);
        }
        auto root = scratch.commit();
        World state(store, root), initial(store, root);
        AccessRecorder reads(state);
        StateView &execution = trie_log ? static_cast<StateView &>(reads) : state;
        if (trie_log && has_state) {
            // Use the normalized fields, excluding dispatch-only changes.
            for (auto &[address, opts] : logged_overrides.items()) {
                auto &slots = reads.touched[fixed<Address>(unhex(address))];
                for (auto name : {"state", "stateDiff"})
                    if (opts.contains(name))
                        for (auto &[key, _] : opts.at(name).items())
                            slots.insert(fixed<Bytes32>(unhex(key)));
            }
        }
        // Pre-Bogota simulations hash unsigned legacy envelopes with v=0.
        // Keep their fields for full JSON replies. The signed transaction
        // decoder correctly rejects this encoding.
        std::vector<std::pair<size_t, Transaction>> unsigned_legacy;
        auto finish = [&](bytes senders, Json result) {
            Json response = h.json();
            if (trie_log)
                response["trieLog"] = hex_data(bonsai_log(store, parent, h, reads));
            response["uncles"] = Json::array();
            response["size"] = qty(block.encoded_size());
            if (h.rev >= R::SHANGHAI) {
                auto values = Json::array();
                for (auto &w : h.withdrawals)
                    values.push_back({{"address", hex_data(w.recipient)},
                                      {"index", qty(w.index)},
                                      {"validatorIndex", qty(w.validator_index)},
                                      {"amount", qty(w.amount_in_gwei)}});
                response["withdrawals"] = std::move(values);
            }
            auto transactions = Json::array();
            auto legacy = unsigned_legacy.begin();
            for (size_t i = 0; i < block.txs.size(); i++) {
                auto &raw = block.txs[i];
                if (legacy != unsigned_legacy.end() && legacy->first == i) {
                    transactions.push_back(transaction_json(raw, legacy->second, &h, i));
                    ++legacy;
                } else
                    transactions.push_back(full ? tx_json(raw, &h, i, senders, !strict)
                                                : Json(hex_data(transaction_id(raw))));
                for (auto &log : result.at(i).at("logs"))
                    log["blockHash"] = hex_data(h.hash);
            }
            response["transactions"] = std::move(transactions);
            response["calls"] = std::move(result);
            auto size = response.dump().size();
            if (size > bytes_left)
                throw RpcError(-32000, "simulation exceeds response limit");
            bytes_left -= size;
            out.push_back(std::move(response));
            history.hashes[h.number] = h.hash;
            parent = h;
        };
#ifdef ETHCPP_BOGOTA
        if (use_levm) {
            Json plan = {{"calls", row.value("calls", Json::array())}};
            if (!dispatch.empty())
                plan["dispatch"] = std::move(dispatch);
            if (overrides.contains("blobBaseFee"))
                plan["blobBaseFee"] = qty(*h.blob_base_fee);
            auto [senders, result] =
                simulate_bogota_block(store, history, root, block, rules.blob, std::move(plan), strict,
                                      budget, trie_log ? &reads : nullptr);
            finish(std::move(senders), std::move(result));
            continue;
        }
#endif
        BalBuilder builder;
        auto apply = [&](size_t index, const StateDiff &diff) {
            history.check();
            state.check();
            if (h.rev >= R::AMSTERDAM) {
                builder.record_diff(uint32_t(index), diff, initial);
                initial.check();
            }
            if (trie_log) {
                if (rules.bogota)
                    for (auto &[address, slots] : diff.reads)
                        reads.touched[address].insert(slots.begin(), slots.end());
                for (auto &entry : diff.modified_accounts) {
                    auto &slots = reads.touched[entry.addr];
                    for (auto &[key, _] : entry.modified_storage)
                        slots.insert(key);
                }
                for (auto &addr : diff.deleted_accounts)
                    reads.note(addr);
            }
            state.apply(diff);
        };
        OrbitHashes orbit{hashes};
        if (rules.bogota) {
            apply(0, bogota_system(state, h, orbit, BEACON_ROOTS_ADDRESS,
                                   {h.parent_beacon_block_root.bytes, 32}, nullptr));
            apply(0, bogota_system(state, h, orbit, HISTORY_STORAGE_ADDRESS, {parent.hash.bytes, 32},
                                   nullptr));
        } else
            apply(0, system_call_block_start(execution, h, hashes, h.rev, vm, context));
        auto result = Json::array();
        std::vector<bytes> encoded;
        std::vector<TransactionReceipt> receipts;
        bytes senders;
        size_t log_index = 0;
        int64_t regular = h.gas_limit, state_left = h.gas_limit, cumulative = 0;
        auto record = [&](TransactionReceipt receipt, uint64_t blob_gas,
                          const std::optional<Transfers> &transfers, std::optional<Address> created,
                          bytes frame = {}) {
            apply(block.txs.size(), receipt.state_diff);
            // Refunds restore RPC allowance, never either block gas pool.
            budget -= std::min(budget, uint64_t(receipt.gas_used));
            regular -= receipt.block_gas_used - receipt.state_gas_used;
            state_left -= receipt.state_gas_used;
            if (h.blob_gas_used)
                *h.blob_gas_used += blob_gas;
            cumulative += receipt.gas_used;
            receipt.cumulative_gas_used = cumulative;
            const bool ok = receipt.status == EVMC_SUCCESS;
            Json entry = {{"gasUsed", qty(receipt.gas_used)},
                          {"maxUsedGas", qty(frame.empty() ? hashes.peak : receipt.block_gas_used)},
                          {"status", ok ? "0x1" : "0x0"},
                          {"returnData", ok ? hex_data(receipt.output) : "0x"},
                          {"logs", log_entries(receipt, h, transaction_id(block.txs.back()),
                                               receipts.size(), transfers)}};
            for (auto &log : entry["logs"])
                log["logIndex"] = qty(log_index++);
            if (ok && created) {
                for (auto &m : receipt.state_diff.modified_accounts)
                    if (m.addr == *created && m.code)
                        entry["returnData"] = hex_data(*m.code);
            }
            if (!ok) {
                if (receipt.status == EVMC_REVERT || !frame.empty())
                    entry["error"] = {{"code", 3},
                                      {"message", revert_reason(receipt.output)},
                                      {"data", hex_data(receipt.output)}};
                else
                    entry["error"] = {{"code", -32015},
                                      {"message", evmc_status_code_to_string(receipt.status)}};
            }
            result.push_back(std::move(entry));
            receipt.output = {};
            receipt.state_diff = {};
            if (h.rev < R::BYZANTIUM)
                receipt.post_state = state.checkpoint();
            encoded.push_back(frame.empty() ? rlp_encode(receipt) : std::move(frame));
            receipts.push_back(std::move(receipt));
        };
        auto calls = row.value("calls", Json::array());
        for (auto &call : calls) {
            Header env = h;
            auto remaining = uint64_t(std::max<int64_t>(0, std::min(regular, state_left)));
            // Above the execution cap a strict Amsterdam transaction can
            // reserve the entire remaining state allowance.
            if (h.rev >= R::AMSTERDAM && strict && regular >= MAX_TX_GAS_LIMIT)
                remaining = uint64_t(std::max<int64_t>(0, state_left));
            const auto blob_left = max_blob_gas_per_block(rules.blob) - h.blob_gas_used.value_or(0);
            auto gas = call.contains("gas") ? u64(call.at("gas")) : remaining;
            if (rules.bogota && call.contains("chainId") && u64(call.at("chainId")) != h.chain_id)
                throw RpcError(-32000, "wrong chain id");
            const bool is_frame = rules.bogota && frame_fields(call);
            if (is_frame && db.chain.legacy_queues)
                throw RpcError(-32000, "frames require Hegota devnet 1");
#ifndef ETHCPP_BOGOTA
            if (is_frame) {
                auto raw = frame_envelope(call, env, state, strict, -32602);
                // The signed decoder rejects individual oversized budgets.
                // Check the caller's allowance first, even when adding the
                // two uint64 limits would overflow. The exact reservation
                // below also accounts for intrinsic gas and calldata floors.
                uint256 declared{}, state_grants{};
                for (const auto &f : call.at("frames")) {
                    declared += u64(f.at("executionGas"));
                    state_grants += u64(f.at("stateGas"));
                }
                declared += state_grants;
                if (call.contains("gas") && declared > gas)
                    throw RpcError(-32602, "frame budgets exceed specified gas limit");
                if (declared > budget || state_grants > uint64_t(state_left) ||
                    declared - state_grants > uint64_t(regular))
                    throw RpcError(-38015, "frame gas exceeds simulation allowance");
                const auto blob_gas = call.contains("blobVersionedHashes")
                                          ? call.at("blobVersionedHashes").size() * GAS_PER_BLOB
                                          : 0;
                try {
                    // Check the signed reservation before pricing. execute_frame
                    // validates the fee budget against env, then the sender nonce.
                    const auto info = frame_info(raw);
                    if (call.contains("gas") && info.gas > gas)
                        throw RpcError(-32602, "frame budgets exceed specified gas limit");
                    if (info.gas - uint64_t(state_grants) > uint64_t(regular) ||
                        info.gas > budget || blob_gas > blob_left)
                        throw RpcError(-38015, "frame gas exceeds simulation allowance");
                    auto frame = execute_frame(execution, env, orbit, raw, regular, state_left,
                                               blob_left, cumulative);
                    senders.append(info.sender.bytes, 20);
                    block.txs.push_back(std::move(raw));
                    record(std::move(frame.receipt), blob_gas, {}, {}, std::move(frame.encoded));
                } catch (const FrameValidationError &e) {
                    state.check();
                    history.check();
                    throw RpcError(simulation_error_code(e.reason), e.what());
                } catch (const Invalid &e) {
                    state.check();
                    history.check();
                    throw RpcError(-32000, e.what());
                }
                continue;
            }
#endif
            if (!call.contains("blobVersionedHashes") && !rules.bogota)
                call.erase("maxFeePerBlobGas");
            // DIFFICULTY and PREVRANDAO share the EVM context field. Keep
            // the independent mixHash in the pre-Merge header untouched.
            if (env.rev < R::PARIS)
                env.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
            std::map<size_t, Address> authorities;
            auto tx = parse_call(call, env, state, false, &authorities);
            // A zero blob cap disables fees for relaxed calls only. Strict
            // simulation always validates it against the block context.
            if (strict && tx.type == Transaction::Type::blob)
                env.blob_base_fee = h.blob_base_fee;
            if (tx.nonce == UINT64_MAX)
                throw RpcError(-32603, "nonce has max value");
            if (call.contains("nonce") && strict)
                tx.nonce = u64(call.at("nonce"));
            if (call.contains("gasPrice") && tx.type == Transaction::Type::eip1559)
                tx.type = call.contains("accessList") ? Transaction::Type::access_list
                                                      : Transaction::Type::legacy;
            // In Osaka an explicit per-transaction limit is checked before
            // the remaining block gas and the shared RPC allowance.
            if (strict && h.rev == R::OSAKA) {
                if (!call.contains("gas"))
                    gas = std::min<uint64_t>(gas, MAX_TX_GAS_LIMIT);
                else if (gas > MAX_TX_GAS_LIMIT)
                    throw RpcError(-32602,
                                   make_error_code(evmone::state::GAS_LIMIT_EXCEEDS_MAXIMUM).message());
            }
            if (gas > remaining || (rules.bogota && tx.blob_gas_used() > blob_left))
                throw RpcError(-38015, "block gas limit reached");
            tx.gas_limit = std::min(gas, budget);
            if (!strict && !tx.max_gas_price)
                env.base_fee = 0;
            if (tx.max_gas_price < env.base_fee)
                throw RpcError(-38012, "max fee per gas below base fee");
            // gasPrice can turn a typed call into an unprotected legacy
            // envelope after parsing. The RPC chain ID still applies.
            if (tx.chain_id != h.chain_id)
                throw RpcError(-32000, "transaction was meant for chain id " +
                                           std::to_string(tx.chain_id) + " and not this chain id " +
                                           std::to_string(h.chain_id));
            auto wire = tx;
            if (rules.bogota && wire.type == Transaction::Type::legacy)
                wire.v = 27;
            for (auto &[index, authority] : authorities) {
                hashes.authorities.emplace(&tx.authorization_list.at(index), authority);
                // Besu uses (v=0, r=1, s=1) for the simulated transaction hash.
                // Execution uses the explicit address and an invalid signature.
                auto &auth = wire.authorization_list.at(index);
                auth.r = auth.s = 1;
            }
            if (call.contains("nonce"))
                wire.nonce = u64(call.at("nonce"));
            block.txs.push_back(rlp_encode(wire));
            if (full && wire.type == Transaction::Type::legacy && !wire.v)
                unsigned_legacy.emplace_back(block.txs.size() - 1, std::move(wire));
            senders.append(tx.sender.bytes, 20);
            CallView view(state, tx.sender);
            // Apply the RPC execution limit before checking intrinsic and
            // floor gas. The full call must still fit both block gas pools.
            const bool relaxed = !strict && h.rev >= R::OSAKA && tx.gas_limit > MAX_TX_GAS_LIMIT;
            auto validate = relaxed ? validate_relaxed_call : validate_transaction;
            auto checked =
                validate(view, env, tx, h.rev, regular, state_left, max_blob_gas_per_block(rules.blob));
            state.check();
            if (auto e = std::get_if<std::error_code>(&checked))
                throw RpcError(simulation_error_code(*e), e->message());
            auto props = std::get<TransactionProperties>(checked);
            std::optional<Transfers> transfers;
            if (trace_transfers && h.rev < R::AMSTERDAM)
                transfers.emplace(vm, tx);
            std::optional<Vouches> vouches;
            if (rules.bogota)
                vouches.emplace();
            const BlockHashes &source = rules.bogota ? static_cast<const BlockHashes &>(orbit) : hashes;
            hashes.fee_context = &source;
            auto receipt = transition(execution, env, source, tx, h.rev, vm, context, props);
            hashes.fee_context = &hashes;
            if (vouches)
                vouches->apply(receipt.state_diff);
            hashes.authorities.clear();
            std::optional<Address> created;
            if (!tx.to) {
                auto hash = digest(rlp::encode_tuple(tx.sender, tx.nonce));
                created = fixed<Address>({hash.bytes + 12, 20});
            }
            record(std::move(receipt), tx.blob_gas_used(), transfers, created);
        }
        auto end = receipts.size() + 1;
        std::optional<uint64_t> reward;
        if (h.rev < R::PARIS)
            reward = (h.rev < R::BYZANTIUM    ? 5
                      : h.rev < R::PETERSBURG ? 3
                                              : 2) *
                     1000000000000000000ULL;
        apply(end, finalize(execution, h.rev, h.coinbase, reward, h.ommers, h.withdrawals));
        if (h.rev >= R::PRAGUE) {
            auto deposits = collect_deposit_requests(db.chain.contracts, receipts);
            require(deposits.has_value(), "invalid deposits");
            std::vector<Requests> requests;
            requests.push_back(std::move(*deposits));
            if (rules.bogota) {
                for (auto &address : bogota_requests(db.chain))
                    apply(end, bogota_system(state, h, orbit, address, {}, &requests));
            } else {
                auto system =
                    system_call_block_end(db.chain.contracts, execution, h, hashes, h.rev, vm, context);
                if (auto error = std::get_if<std::error_code>(&system))
                    throw RpcError(-32000, error->message());
                auto &after = std::get<RequestsResult>(system);
                apply(end, after.state_diff);
                for (auto &req : after.requests)
                    requests.push_back(std::move(req));
            }
            h.requests = calculate_requests_hash(requests);
        }
        if (h.rev >= R::AMSTERDAM)
            h.bal = digest(builder.build().rlp_encode());
        h.tx_root = ordered_root(block.txs);
        h.receipt_root = ordered_root(encoded);
        h.bloom = compute_bloom_filter(receipts);
        h.state_root = state.commit();
        h.gas_used = h.gas_limit - std::min(regular, state_left);
        h.withdrawal_root = withdrawal_root(h.withdrawals);
        h.hash = digest(h.encode());
        finish(std::move(senders), std::move(result));
    }
    return out;
}
} // namespace eth
