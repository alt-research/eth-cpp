#include <test/state/system_contracts.hpp>
#include "trace.hpp"
#include "dao.hpp"
#include "opcode_gas.hpp"
#include "rpc_fields.hpp"
#include "storage_rpc.hpp"
#include "parity.hpp"
#include "parity_vm.hpp"
#include <algorithm>
#include <cstdlib>
#include <ostream>
#include "bogota.hpp"
#include <test/state/precompiles.hpp>
#include "interpreter.hpp"
#include "frame.hpp"
#include "orbit_evm.hpp"
#include <evmone/execution_state.hpp>
#include <evmone/create_address.hpp>
#include <evmone/delegation.hpp>
#include <evmone/instructions_traits.hpp>

namespace eth {
extern thread_local bool trace_implicit_stop, trace_interrupted;
// Parse Go duration strings as used by Geth's trace timeout. Stay in integer
// nanoseconds for whole values and round each fractional part towards zero.
static std::chrono::nanoseconds trace_duration(std::string_view input) {
    constexpr auto bad = "invalid trace timeout";
    const bool negative = input.starts_with('-');
    if (negative || input.starts_with('+'))
        input.remove_prefix(1);
    require(!input.empty(), bad);
    if (input == "0")
        return {};
    uint64_t total = 0;
    while (!input.empty()) {
        auto digit = [&] { return !input.empty() && input.front() >= '0' && input.front() <= '9'; };
        bool any = false;
        uint64_t whole = 0;
        while (digit()) {
            auto d = unsigned(input.front() - '0');
            require(whole <= (UINT64_MAX - d) / 10, bad);
            whole = whole * 10 + d;
            input.remove_prefix(1);
            any = true;
        }
        uint64_t fraction = 0, scale = 1;
        if (input.starts_with('.')) {
            input.remove_prefix(1);
            while (digit()) {
                if (scale <= UINT64_MAX / 10) {
                    fraction = fraction * 10 + unsigned(input.front() - '0');
                    scale *= 10;
                }
                input.remove_prefix(1);
                any = true;
            }
        }
        require(any, bad);
        auto n = input.find_first_of(".0123456789");
        auto suffix = input.substr(0, n);
        input.remove_prefix(suffix.size());
        const uint64_t unit = suffix == "ns"                                         ? 1
                              : (suffix == "us" || suffix == "µs" || suffix == "μs") ? 1000
                              : suffix == "ms"                                       ? 1000000
                              : suffix == "s"                                        ? 1000000000
                              : suffix == "m"                                        ? 60000000000
                              : suffix == "h"                                        ? 3600000000000
                                                                                     : 0;
        require(unit != 0, bad);
        const auto part = uint64_t(intx::uint128{unit} * fraction / scale);
        require(part <= INT64_MAX - total && whole <= (INT64_MAX - total - part) / unit, bad);
        total += whole * unit + part;
    }
    return std::chrono::nanoseconds(negative ? 0 : total);
}

thread_local TraceBudget::Clock::time_point TraceBudget::deadline = Clock::time_point::max();

// Geth embeds logger options at the top level. Ethrex accepts them in
// tracerConfig for opcodeTracer. Besu prioritizes enableMemory when both
// spellings are present. Normalize before either backend sees the options.
Json opcode_options(const Json &options) {
    const auto named = options.value("tracer", "") == "opcodeTracer";
    auto cfg = Json::object();
    auto add = [&](const Json &input, bool nested) {
        for (auto &[key, value] : input.items()) {
            if (key == "limit") {
                require(value.is_number_unsigned() && value.get<uint64_t>() <= INT64_MAX,
                        "expected a nonnegative integer trace limit");
            } else if (key == "disableStack" || key == "disableStorage" || key == "enableMemory" ||
                       key == "disableMemory" || key == "enableReturnData") {
                require(value.is_boolean(), "expected boolean trace option");
            } else {
                require(!nested, "unsupported opcode tracer option");
                continue;
            }
            require(!cfg.contains(key) || value == cfg.at(key), "conflicting opcode tracer options");
            cfg[key] = value;
        }
    };
    add(options, false);
    if (named && options.contains("tracerConfig") && !options.at("tracerConfig").is_null()) {
        require(options.at("tracerConfig").is_object(), "expected opcode tracer options");
        add(options.at("tracerConfig"), true);
    }
    if (cfg.contains("disableMemory")) {
        if (!cfg.contains("enableMemory"))
            cfg["enableMemory"] = !cfg.at("disableMemory").get<bool>();
        cfg.erase("disableMemory");
    }
    return cfg;
}

TraceBudget::TraceBudget(const Json &options) : previous(deadline), started(Clock::now()) {
    require(options.is_object(), "expected trace options");
    // We trace from retained state, so no ancestor re-execution is needed.
    // Validate the caller's budget at admission as Ethrex does.
    if (const auto it = options.find("reexec"); it != options.end() && !it->is_null()) {
        require(it->is_number_unsigned(), "expected a nonnegative integer reexec");
        require(it->get<uint64_t>() <= 1024, "reexec exceeds maximum allowed value (1024)");
    }
    const auto tracer = options.value("tracer", "");
    if (tracer.empty() || tracer == "opcodeTracer")
        opcode_options(options);
    else
        require(!options.contains("limit"), "limit requires an opcode trace");
    if (tracer != "opcodeTracer" && options.contains("tracerConfig")) {
        const auto &cfg = options.at("tracerConfig");
        require(!cfg.contains("timeout") && !cfg.contains("limit"),
                "trace budgets must be top-level options");
        if (tracer == "keccak256PreimageTracer")
            require(cfg.is_null() || (cfg.is_object() && cfg.empty()),
                    "keccak256PreimageTracer has no options");
    }
    if (options.contains("overrides") && !options.at("overrides").is_null())
        throw RpcError(-32000, "trace chain overrides unavailable");
    const auto duration = options.contains("timeout") && !options.at("timeout").is_null()
                              ? trace_duration(str(options.at("timeout")))
                              : std::chrono::seconds(5);
    if (duration.count() <= 0)
        throw RpcError(-32000, "execution timeout");
    deadline =
        std::min(previous, started + std::min(Clock::time_point::max() - started,
                                              std::chrono::duration_cast<Clock::duration>(duration)));
}
uint64_t TraceBudget::remaining_ns() {
    if (deadline == Clock::time_point::max())
        return 0;
    auto left = std::chrono::duration_cast<std::chrono::nanoseconds>(deadline - Clock::now());
    if (left.count() <= 0)
        throw RpcError(-32000, "execution timeout");
    return uint64_t(left.count());
}
size_t TraceBudget::response_limit() {
    static const auto limit = []() -> size_t {
        constexpr size_t maximum = 32u << 20;
        const auto value = std::getenv("ETHCPP_TRACE_BYTES");
        if (!value)
            return maximum;
        auto cap = u64(std::string{value});
        require(cap > 0 && cap <= maximum, "invalid ETHCPP_TRACE_BYTES");
        return cap;
    }();
    return limit;
}
void TraceBudget::charge(size_t &remaining, const Json &value) {
    check();
    // Count the actual compact JSON including escaping. Avoid allocating
    // another copy of a large result just to learn its wire size.
    struct Counter final : std::streambuf {
        size_t &left;
        explicit Counter(size_t &n) : left(n) {}
        std::streamsize xsputn(const char *, std::streamsize n) override {
            if (size_t(n) > left)
                throw RpcError(-32000, "trace exceeds response budget");
            if ((left >> 16) != ((left - size_t(n)) >> 16))
                TraceBudget::check();
            left -= size_t(n);
            return n;
        }
        int_type overflow(int_type ch) override {
            if (!traits_type::eq_int_type(ch, traits_type::eof()))
                xsputn(nullptr, 1);
            return traits_type::not_eof(ch);
        }
    } counter{remaining};
    std::ostream output(&counter);
    output.exceptions(std::ios::badbit | std::ios::failbit);
    output << value;
    check();
}
Json TraceBudget::finish(Json item) {
    auto remaining = response_limit();
    charge(remaining, item);
    return item;
}

void override_block(Header &h, const Json &opts) {
    require(opts.is_object(), "expected block overrides");
    for (auto &[k, v] : opts.items()) {
        if (k == "number" || k == "gasLimit" || k == "time" || k == "timestamp" ||
            k == "baseFeePerGas" || k == "difficulty") {
            auto n = u64(v);
            require(n <= INT64_MAX, "block override out of range");
            if (k == "number")
                h.number = n;
            else if (k == "gasLimit")
                h.gas_limit = n;
            else if (k == "difficulty") {
                if (h.rev >= Revision::PARIS)
                    throw RpcError(-32602, "block " + std::to_string(h.number) +
                                               ": difficulty override is not allowed after the merge");
                h.difficulty = n;
            } else if (k == "baseFeePerGas")
                h.base_fee = n;
            else
                h.timestamp = n;
        } else if (k == "prevRandao")
            h.prev_randao = field<Bytes32>(v);
        else if (k == "feeRecipient" || k == "coinbase")
            h.coinbase = field<Address>(v);
        else if (k == "blobBaseFee")
            h.blob_base_fee = quantity(v);
        else if (k.size() <= 64)
            throw Invalid("unknown field " + Json(k).dump() + " in block override");
        else
            throw Invalid("unsupported block override");
    }
}
const char *bogota_opcode(uint8_t op) {
    switch (op) {
    case 0xa5:
        return "VOUCH";
    case 0xa7:
        return "SETSELFDELEGATE";
    case 0xaa:
        return "APPROVE";
    case 0xb0:
        return "TXPARAM";
    case 0xb1:
        return "FRAMEDATALOAD";
    case 0xb2:
        return "FRAMEDATACOPY";
    case 0xb3:
        return "FRAMEPARAM";
    case 0xb4:
        return "HASCLAIM";
    default:
        return nullptr;
    }
}

namespace {
std::string describe(evmc_status_code status) {
    switch (status) {
    case EVMC_REVERT:
        return "execution reverted";
    case EVMC_OUT_OF_GAS:
        return "out of gas";
    case EVMC_STATIC_MODE_VIOLATION:
        return "write protection";
    case EVMC_INVALID_INSTRUCTION:
        return "invalid opcode: INVALID";
    case EVMC_BAD_JUMP_DESTINATION:
        return "invalid jump destination";
    default:
        return evmc_status_code_to_string(status);
    }
}
void finish(Json &frame, int64_t used, evmc_status_code status, View out, bool keep_create_target) {
    frame["gasUsed"] = qty(used);
    if (!out.empty())
        frame["output"] = hex_data(out);
    if (status != EVMC_SUCCESS) {
        if (!frame.contains("error"))
            frame["error"] = describe(status);
        if (status == EVMC_REVERT) {
            if (auto reason = unpack_revert(out); reason && !reason->empty())
                frame["revertReason"] = std::move(*reason);
        }
        if (!keep_create_target && (frame.at("type") == "CREATE" || frame.at("type") == "CREATE2"))
            frame.erase("to");
    }
}
void clear_logs(Json &frame) {
    frame.erase("logs");
    if (frame.contains("calls"))
        for (auto &sub : frame.at("calls"))
            clear_logs(sub);
}
// LEVM records numeric event positions in the complete call tree. Filtering
// precompiles is a display option and preserves those original positions.
void bogota_calls(Json &tree, Revision rev, const Json &cfg) {
    if (cfg.value("onlyTopCall", false)) {
        tree.erase("calls");
        if (tree.contains("logs"))
            for (auto &log : tree.at("logs"))
                log["position"] = 0;
    } else if (!cfg.value("includePrecompiles", true) && tree.contains("calls")) {
        auto &children = tree.at("calls").get_ref<Json::array_t &>();
        std::erase_if(children, [&](const Json &child) {
            const auto &type = str(child.at("type"));
            return (type.ends_with("CALL") || type == "CALLCODE") &&
                   is_precompile(rev, field<Address>(child.at("to")));
        });
        for (auto &child : children)
            bogota_calls(child, rev, cfg);
        if (children.empty())
            tree.erase("calls");
    }
}

// Trace a private VM. The host proxy forwards each operation to the original
// evmone host, including calls to precompiles and addresses with empty code.
class Trace final : public RefundTracer {
    struct Op {
        View code;
        int64_t gas = 0, returned = 0, refund = 0, revert_spill = 0;
        Address address;
        size_t index = SIZE_MAX;
        int opcode = -1, height = 0;
        std::string key, stored;
    };
    struct Call {
        Json value;
        Address addr;
        size_t start;
        bytes deployed{};
    };
    struct PendingCall {
        Address to;
        uint256 value;
        int64_t gas, state_gas;
        size_t offset, size;
    };
    std::optional<PendingCall> pending;
    const Json *reference;
    std::span<const TraceFrameUsage> frame_usage;
    bool parity = false;
    std::optional<ParityVM> parity_vm;
    // The ordinary call tracer records nested calls consecutively on its
    // aggregate root. Keep one boundary per host return so a flat trace can
    // group them by EIP-8141 frame after all gas charges have settled.
    struct FrameCalls {
        Json rows = Json::array();
        std::vector<size_t> ends;
        uint64_t state_limit = 0;
        std::string error;
        void group(Json &root, int64_t state_used) {
            size_t next = 0;
            for (size_t i = 0; i < ends.size(); ++i)
                while (next < ends[i])
                    rows[i]["calls"].push_back(std::move(root.at("calls").at(next++)));
            root["calls"] = std::move(rows);
            root["to"] = hex_data(frame_entry_point);
            root["stateGasReservoir"] = qty(state_limit);
            root["stateGasUsed"] = qty(state_used);
            if (!error.empty())
                root["error"] = error;
        }
    };
    std::optional<FrameCalls> frame_calls;
    std::optional<int64_t> root_gas_left;
    std::vector<Op> ops;
    std::vector<Call> frames;
    Json steps = Json::array();
    std::map<Address, Json> slots;
    std::exception_ptr failure;
    Address contract{};
    bool is_create = false, four = false;
    Revision revision{};
    Json selectors = Json::object();
    Json preimages;
    std::unique_ptr<OpcodeGas> opcode_gas;

    void charge_opcode(const Op &op, int64_t left, evmc_status_code status = EVMC_SUCCESS) {
        if (op.opcode < 0)
            return;
        auto cost = std::max<int64_t>(op.gas - left, 0);
        if (status == EVMC_OUT_OF_GAS) {
            // The SSTORE reentrancy sentry fails before charging any gas.
            const bool sentry =
                op.opcode == OP_SSTORE && revision >= Revision::ISTANBUL && op.gas <= CALL_STIPEND;
            cost = sentry ? 0 : op.gas;
        } else if (status != EVMC_SUCCESS && status != EVMC_REVERT) {
            // EVMC zeroes gas_left on exceptional exit. Do not attribute the
            // frame burn to an invalid or otherwise rejected instruction.
            cost = std::min<int64_t>(op.gas, OpcodeGas::precharge(revision, uint8_t(op.opcode)));
        } else {
            // Remove the nested call or creation's spent gas. A value
            // stipend was supplied by the VM even on a light failure.
            cost = std::max<int64_t>(0, cost + op.returned);
        }
        opcode_gas->add(uint8_t(op.opcode), uint64_t(cost));
    }

    // Geth observes the KECCAK256 arguments before memory expansion, even
    // in frames that subsequently revert. Never expand the VM's own memory.
    void record_keccak(const uint256 *stack, const ExecutionState &state) {
        const auto available = size_t(state.memory.size());
        const auto ceiling = available + (1u << 20); // Geth's memoryPadLimit.
        if (*stack > ceiling || stack[-1] > ceiling - size_t(*stack))
            return;
        const auto offset = size_t(*stack), length = size_t(stack[-1]);
        if (length > TraceBudget::response_limit() / 2)
            throw RpcError(-32000, "trace exceeds response budget");
        View memory{state.memory.end() - available, available};
        auto input = memory.substr(std::min(available, offset), length);
        bytes padded;
        if (input.size() < length) {
            padded.assign(input);
            padded.resize(length, 0);
            input = padded;
        }
        auto key = hex_data(digest(input));
        if (!preimages.contains(key)) {
            charge(74 + 2 * length);
            preimages[key] = hex_data(input);
        }
    }
    void count_selector(View data, Address to) {
        if (data.size() < 4 || is_precompile(revision, to))
            return;
        auto key = hex_data(data.substr(0, 4)) + "-" + std::to_string(data.size() - 4);
        if (!selectors.contains(key))
            charge(80);
        selectors[key] = selectors.value(key, 0) + 1;
    }
    bool calls, top, logs, stack{}, storage{}, memory{}, returndata{}, include_precompiles;
    bool bogota = false, frame_tx = false, noop = false, named_opcode = false;
    size_t ticks = 0, log_bytes = 0, byte_limit = 0;
    size_t step_cap = SIZE_MAX, limit = SIZE_MAX;
    size_t saved_logs = 0, saved_children = 0, saved_index = 0;
    size_t log_index = 0, budget = 32u << 20;
    evmc_host_interface original{};
    static inline thread_local Trace *active = nullptr;
    template <class F> void guard(F &&fn) noexcept {
        if (!failure)
            try {
                fn();
            } catch (...) {
                failure = std::current_exception();
                trace_interrupted = true;
            }
    }
    void charge(size_t bytes) {
        if (bytes > budget)
            throw RpcError(-32000, "trace exceeds response budget");
        budget -= bytes;
    }
    void settle(Op &last, int64_t left, const uint256 *loaded = nullptr) {
        if (last.index == SIZE_MAX)
            return;
        auto &row = steps.at(last.index);
        row["gasCost"] = last.gas - left + last.returned;
        // Publish an SSTORE only after the VM accepted it. An exceptional
        // child can return to a caller sharing the same storage context.
        if (!last.key.empty() && (loaded || !last.stored.empty())) {
            auto &values = slots[last.address];
            values[last.key] = last.stored.empty() ? hex_data(intx::be::store<Bytes32>(*loaded))
                                                  : std::move(last.stored);
            charge(160 * values.size());
            row["storage"] = values;
        }
        last.key.clear();
        last.stored.clear();
        last.returned = 0;
        if (byte_limit)
            log_bytes += row.dump().size();
    }
    void on_execution_start(Revision, const evmc_message &m, bytes_view code) noexcept override {
        if (noop)
            return;
        guard([&] {
            auto addr = fixed<Address>({m.recipient.bytes, 20});
            if (parity_vm)
                parity_vm->begin(code);
            ops.emplace_back().code = code;
            ops.back().address = addr;
            if (calls && (!top || m.depth == 0))
                frames.back().addr = addr;
        });
    }
    // A failed endowment or nonce check returns before Host::call.
    // Reconstruct the attempt without warming the prospective recipient.
    // Gas is forwarded after memory and initcode cost.
    void create_attempt(const Op &op, uint8_t byte, const uint256 *s, int height, int64_t gas,
                        const ExecutionState &st) {
        auto create2 = byte == 0xf5;
        auto cost = instr::gas_costs[st.rev][byte];
        if (cost < 0 || st.in_static_mode() || height < (create2 ? 4 : 3) || gas < cost ||
            (st.rev < Revision::OSAKA && st.msg->depth >= 1024))
            return;
        const bool insufficient =
            *s && intx::be::load<uint256>(st.host.get_balance(st.msg->recipient)) < *s;
        if (!insufficient && (!parity || st.host.get_nonce(st.msg->recipient) != MAX_NONCE))
            return;
        if (s[-2] > (32u << 20) || (s[-2] && s[-1] > (32u << 20)))
            return;
        auto size = size_t(s[-2]), offset = size ? size_t(s[-1]) : 0;
        const size_t max_initcode =
            st.rev >= Revision::AMSTERDAM ? MAX_INITCODE_SIZE_AMSTERDAM : MAX_INITCODE_SIZE;
        if (st.rev >= Revision::SHANGHAI && size > max_initcode)
            return;
        auto mem_cost = [](size_t size) -> int64_t {
            auto words = (size + 31) / 32;
            return 3 * words + words * words / 512;
        };
        gas -= cost + std::max<int64_t>(0, mem_cost(offset + size) - mem_cost(st.memory.size()));
        gas -= int64_t((size + 31) / 32) * (6 * create2 + 2 * (st.rev >= Revision::SHANGHAI));
        if (gas < 0)
            return;
        if (st.rev >= Revision::TANGERINE_WHISTLE)
            gas -= gas / 64;
        charge(360 + 2 * size);
        bytes data(size, 0);
        if (offset < st.memory.size())
            std::copy_n(st.memory.end() - st.memory.size() + offset,
                        std::min(size, st.memory.size() - offset), data.begin());
        Address target{};
        if (reads || keep_create_target) {
            target =
                create2 ? compute_create2_address(op.address, intx::be::store<Bytes32>(s[-3]), data)
                        : compute_create_address(op.address, st.host.get_nonce(st.msg->recipient));
            if (reads)
                reads->note(target);
        }
        if (!top) {
            frames.back().value["calls"].push_back(
                {{"type", create2 ? "CREATE2" : "CREATE"},
                 {"from", hex_data(op.address)},
                 {"input", hex_data(data)},
                 {"value", qty(*s)},
                 {"gas", qty(gas)},
                 {"gasUsed", "0x0"},
                 {"error",
                  insufficient ? "insufficient balance for transfer" : "nonce uint64 overflow"}});
            if (keep_create_target)
                frames.back().value.at("calls").back()["to"] = hex_data(target);
        }
    }
    // CALL and CALLCODE check the endowment inside the VM, after charging
    // access and memory costs. A normal call consumes pending in enter().
    // If execution continues without entering the host, the VM has returned
    // all forwarded gas (including the stipend) to its caller.
    void short_call(const Op &op, int64_t gas, const ExecutionState &st) {
        auto p = *pending;
        pending.reset();
        if ((!include_precompiles && is_precompile(revision, p.to)) || p.offset > st.memory.size() ||
            p.size > st.memory.size() - p.offset)
            return;
        auto available = gas - CALL_STIPEND;
        if (revision >= Revision::AMSTERDAM && op.opcode == 0xf1 &&
            !st.host.account_exists(to_evmc_address(p.to)))
            available -= std::max<int64_t>(0, NEW_ACCOUNT_STATE_GAS - p.state_gas);
        if (revision >= Revision::TANGERINE_WHISTLE)
            available -= available / 64;
        auto forwarded = std::min(p.gas, available) + CALL_STIPEND;
        charge(360 + 2 * p.size);
        View input;
        if (p.size)
            input = {st.memory.end() - st.memory.size() + p.offset, p.size};
        frames.back().value["calls"].push_back({{"type", op.opcode == 0xf1 ? "CALL" : "CALLCODE"},
                                                {"from", hex_data(op.address)},
                                                {"to", hex_data(p.to)},
                                                {"input", hex_data(input)},
                                                {"value", qty(p.value)},
                                                {"gas", qty(forwarded)},
                                                {"gasUsed", "0x0"},
                                                {"error", "insufficient balance for transfer"}});
    }
    void note_access(uint8_t byte, const uint256 *s, int height, const ExecutionState &st) {
        if (height < instr::traits[byte].stack_height_required ||
            instr::gas_costs[st.rev][byte] == instr::undefined)
            return;
        // Frame execution reads through AccessRecorder. A cold SLOAD can
        // run out of gas after warming the slot but before reading it.
        if ((byte == OP_SLOAD && !frame_tx) || byte == OP_SSTORE) {
            auto slot = intx::be::store<Bytes32>(*s);
            reads->note(ops.back().address, &slot);
        } else if (byte == 0x31 || byte == 0x3b || byte == 0x3c || byte == 0x3f) {
            reads->note(intx::be::trunc<Address>(*s));
        } else if (byte == 0xf1 || byte == 0xf2 || byte == 0xf4 || byte == 0xfa) {
            auto addr = intx::be::trunc<evmc::address>(s[-1]);
            reads->note(to_address(addr));
            if (st.rev >= Revision::PRAGUE)
                if (auto target = get_delegate_address(st.host, addr))
                    reads->note(to_address(*target));
        }
    }
    void on_instruction_start(uint32_t pc, const uint256 *s, int height, int64_t gas,
                              const ExecutionState &st) noexcept override {
        guard([&] {
            // evm2 skips the synthetic padding STOP for empty initcode.
            if (opcode_gas && st.code.empty())
                return;
            // Poll even with a completed prefix or a tracer that records no
            // opcodes. The generated dispatch checks the flag after this hook.
            if ((ticks++ & 255) == 0)
                TraceBudget::check();
            if (!preimages.is_null() && pc < st.code.size() && st.code[pc] == OP_KECCAK256 &&
                height >= 2)
                record_keccak(s, st);
            if (noop)
                return;
            auto &op = ops.back();
            if (parity_vm)
                parity_vm->instruction(pc, s, height, gas, st);
            uint8_t byte = pc < op.code.size() ? op.code[pc] : 0;
            if (opcode_gas) {
                if (bogota && ticks > step_cap)
                    throw RpcError(-32000, "trace exceeds step budget");
                charge_opcode(op, gas);
                op.opcode = byte;
                op.gas = gas;
                const bool value = (byte == OP_CALL || byte == OP_CALLCODE) && height >= 7 && s[-2];
                op.returned = value ? CALL_STIPEND : 0;
                return;
            }
            if (calls) {
                if (reads && gas >= instr::gas_costs[st.rev][byte] &&
                    !(byte == 0x55 && st.rev >= Revision::ISTANBUL && gas <= CALL_STIPEND))
                    note_access(byte, s, height, st);
                if (pending)
                    short_call(op, gas, st);
                if (!top && (byte == 0xf1 || byte == 0xf2) && height >= 7 && s[-2] &&
                    (st.rev >= Revision::OSAKA || st.msg->depth < MAX_CALL_DEPTH)) {
                    pending = PendingCall{intx::be::trunc<Address>(s[-1]),
                                          s[-2],
                                          int64_t(std::min(*s, uint256{INT64_MAX})),
                                          st.state_gas.left,
                                          s[-4] ? size_t(s[-3]) : 0,
                                          size_t(s[-4])};
                }
                if ((!top || reads) && (byte == 0xf0 || byte == 0xf5))
                    create_attempt(op, byte, s, height, gas, st);
                op.gas = gas;
                op.height = height;
                op.opcode = byte;
                return;
            }
            settle(op, gas, height ? s : nullptr);
            if (steps.size() >= limit || (byte_limit && log_bytes > byte_limit)) {
                op.index = SIZE_MAX;
                return;
            }
            if (steps.size() >= step_cap)
                throw RpcError(-32000, "trace exceeds step budget");
            op.opcode = byte;
            op.index = steps.size();
            op.gas = gas;
            if (byte == OP_REVERT)
                op.revert_spill = st.state_gas.spilled;
            charge(144 + (stack ? height * 72 : 0));
            const char *name = instr::traits[byte].name;
            std::string mnemonic = name && instr::gas_costs[st.rev][byte] != instr::undefined
                                       ? std::string(name)
                                       : "opcode " + qty(byte) + " not defined";
            if (byte == 0x44)
                mnemonic = st.rev < Revision::PARIS ? "DIFFICULTY" : "PREVRANDAO";
            if (bogota)
                if (auto fork_name = bogota_opcode(byte))
                    mnemonic = fork_name;
            Json row = {{"pc", pc}, {"op", mnemonic}, {"gas", gas}, {"depth", ops.size()}};
            if (stack) {
                auto values = Json::array();
                for (int i = height; i > 0; --i)
                    values.push_back(qty(s[1 - i]));
                row["stack"] = std::move(values);
            }
            if (named_opcode && !stack)
                row["stack"] = nullptr;
            if ((bogota || named_opcode) && memory)
                row["memSize"] = st.memory.size();
            if (memory && (bogota || named_opcode || st.memory.size())) {
                charge(3 * st.memory.size());
                auto words = Json::array();
                for (size_t n = st.memory.size(); n >= 32; n -= 32)
                    words.push_back(hex_data({st.memory.end() - n, 32}));
                row["memory"] = std::move(words);
            }
            if (returndata && (bogota || named_opcode || !st.memory.return_data().empty())) {
                charge(2 * st.memory.return_data().size());
                row["returnData"] = hex_data(st.memory.return_data());
            }
            // StructLog reports the transaction counter before the opcode.
            // evmone tracks only this frame's delta, merging it into the
            // suspended caller on success and discarding it on rollback.
            // The suspended caller already includes the EIP-7702 credit.
            const auto prior = ops.size() == 1 ? authorization_refund : ops[ops.size() - 2].refund;
            op.refund = prior + st.gas_refund;
            if (op.refund > 0)
                row["refund"] = op.refund;
            if (storage && (byte == 0x54 || byte == 0x55) && height >= (byte == 0x54 ? 1 : 2)) {
                op.key = hex_data(intx::be::store<Bytes32>(*s));
                if (byte == 0x55)
                    op.stored = hex_data(intx::be::store<Bytes32>(s[-1]));
            }
            steps.push_back(std::move(row));
        });
    }
    void on_execution_end(const evmc_result &r) noexcept override {
        if (noop)
            return;
        guard([&] {
            pending.reset();
            auto &last = ops.back();
            if (opcode_gas) {
                charge_opcode(last, r.gas_left, r.status_code);
                ops.pop_back();
                return;
            }
            if (parity_vm)
                parity_vm->end(r);
            if (ops.size() == 1)
                root_gas_left = r.gas_left;
            if (!calls) {
                if (r.status_code != EVMC_SUCCESS)
                    last.key.clear();
                // evmone has already credited spilled state gas on rollback
                // (EIP-8037). Measure REVERT itself before that frame credit.
                auto left = r.gas_left;
                if (r.status_code == EVMC_REVERT && last.opcode == OP_REVERT)
                    left -= last.revert_spill;
                settle(last, left);
                // REVERT completed. The frame reports its rollback independently
                // of the opcode, which only gets an error on exceptional halt.
                if (last.index != SIZE_MAX && r.status_code != EVMC_SUCCESS &&
                    r.status_code != EVMC_REVERT) {
                    auto &step = steps.at(last.index);
                    step["gasCost"] = 0;
                    step.erase("storage");
                    auto name = instr::traits[last.opcode].name;
                    step["error"] = r.status_code == EVMC_UNDEFINED_INSTRUCTION
                                        ? "invalid opcode: " + (name ? std::string(name)
                                                                     : step.at("op").get<std::string>())
                                        : describe(r.status_code);
                }
            } else if ((!top || ops.size() == 1) && r.status_code == EVMC_SUCCESS && r.output_size &&
                       frames.back().value.at("type").get_ref<const std::string &>().starts_with(
                           "CREATE")) {
                charge(r.output_size * 2);
                frames.back().deployed.assign(r.output_data, r.output_size);
            }
            if (calls && (!top || ops.size() == 1) && last.opcode >= 0 &&
                !(frame_tx && ops.size() == 1)) {
                auto &f = frames.back().value;
                if (r.status_code == EVMC_UNDEFINED_INSTRUCTION) {
                    auto name = instr::traits[last.opcode].name;
                    f["error"] =
                        std::string("invalid opcode: ") +
                        (name ? std::string(name) : "opcode " + qty(last.opcode) + " not defined");
                }
                if (r.status_code == EVMC_OUT_OF_GAS && revision >= Revision::ISTANBUL &&
                    last.opcode == 0x55 && last.gas <= CALL_STIPEND)
                    f["error"] = "out of gas: not enough gas for reentrancy sentry";
                if (r.status_code == EVMC_STACK_UNDERFLOW)
                    f["error"] = "stack underflow (" + std::to_string(last.height) + " <=> " +
                                 std::to_string(instr::traits[last.opcode].stack_height_required) + ")";
            }
            ops.pop_back();
        });
    }
    void enter(const evmc_message &m) {
        pending.reset();
        charge(320 + 2 * m.input_size);
        auto &parent = frames.back();
        auto kind = m.kind;
        bool create = kind == EVMC_CREATE || kind == EVMC_CREATE2;
        bool stat = ops.back().opcode == 0xfa;
        Json f = {{"from", hex_data(parent.addr)},
                  {"input", hex_data({m.input_data, m.input_size})},
                  {"gas", qty(m.gas)},
                  {"type", kind == EVMC_DELEGATECALL ? "DELEGATECALL"
                           : kind == EVMC_CALLCODE   ? "CALLCODE"
                           : kind == EVMC_CREATE     ? "CREATE"
                           : kind == EVMC_CREATE2    ? "CREATE2"
                           : stat                    ? "STATICCALL"
                                                     : "CALL"}};
        if (!stat)
            f["value"] = qty(intx::be::unsafe::load<uint256>(m.value.bytes));
        if (!create)
            f["to"] = hex_data({kind == EVMC_CALL ? m.recipient.bytes : m.code_address.bytes, 20});
        frames.push_back({std::move(f), fixed<Address>({m.recipient.bytes, 20}), log_index});
    }
    void creation_error(Call &frame, evmc_status_code status) const {
        // Initcode can succeed while the subsequent code deposit fails.
        if (status == EVMC_FAILURE && !frame.deployed.empty()) {
            auto limit = revision >= Revision::AMSTERDAM ? MAX_CODE_SIZE_AMSTERDAM : MAX_CODE_SIZE;
            frame.value["error"] =
                revision >= Revision::SPURIOUS_DRAGON && frame.deployed.size() > size_t(limit)
                    ? "max code size exceeded"
                    : "contract creation code storage out of gas";
        }
    }
    void leave(const evmc_message &m, const evmc_result &r) {
        auto child = std::move(frames.back());
        frames.pop_back();
        if (m.kind == EVMC_CREATE || m.kind == EVMC_CREATE2)
            child.value["to"] = hex_data({m.recipient.bytes, 20});
        if (r.status_code != EVMC_SUCCESS) {
            clear_logs(child.value);
            log_index = child.start;
        }
        charge(r.output_size * 2);
        auto output = View{r.output_data, r.output_size};
        if (r.status_code == EVMC_SUCCESS && !child.deployed.empty())
            output = child.deployed;
        creation_error(child, r.status_code);
        if (!(m.flags & EVMC_DELEGATED) && is_precompile(revision, to_address(m.code_address)) &&
            (m.kind == EVMC_CALL || m.kind == EVMC_CALLCODE || m.kind == EVMC_DELEGATECALL)) {
            if (!include_precompiles)
                return;
            // EIP-152: evmone rejects malformed length during gas calculation.
            if (revision >= Revision::ISTANBUL && to_address(m.code_address) == 0x09_address &&
                m.input_size != 213 && r.status_code != EVMC_SUCCESS)
                child.value["error"] = "invalid input length";
        }
        // EIP-2537 requires exactly one field element (or a pair for G2).
        if (r.status_code == EVMC_PRECOMPILE_FAILURE && revision >= Revision::PRAGUE &&
            !(m.flags & EVMC_DELEGATED)) {
            auto addr = fixed<Address>({m.code_address.bytes, 20});
            if ((addr == 0x0000000000000000000000000000000000000010_address && m.input_size != 64) ||
                (addr == 0x0000000000000000000000000000000000000011_address && m.input_size != 128))
                child.value["error"] = "invalid input length";
        }
        finish(child.value, m.gas - r.gas_left, r.status_code, output, keep_create_target);
        if (frame_calls) {
            child.value["stateGasReservoir"] = qty(m.state_gas);
            // Parity reports signed subcall usage. The debug flat tracer
            // reserves net state usage for settled transaction frames.
            if (parity) {
                const auto used = m.state_gas - r.state_gas.left + r.state_gas.spilled;
                child.value["stateGasUsed"] = used < 0 ? "-" + qty(-used) : qty(used);
            }
        }
        frames.back().value["calls"].push_back(std::move(child.value));
    }
    static evmc_result call(evmc_host_context *ctx, const evmc_message *m) noexcept {
        auto &t = *active;
        if (t.reads && (m->kind == EVMC_CREATE || m->kind == EVMC_CREATE2))
            t.reads->note(to_address(m->recipient));
        if (t.calls && !t.top)
            t.guard([&] { t.enter(*m); });
        if (t.four && m->kind != EVMC_CREATE && m->kind != EVMC_CREATE2)
            t.guard([&] {
                t.count_selector({m->input_data, m->input_size},
                                 fixed<Address>({m->code_address.bytes, 20}));
            });
        auto start = t.log_index;
        auto result = t.original.call(ctx, m);
        if (t.top && result.status_code != EVMC_SUCCESS)
            t.log_index = start;
        t.guard([&] {
            if (t.parity_vm)
                t.parity_vm->returned(*m, result);
            if (t.opcode_gas)
                t.ops.back().returned -= std::max<int64_t>(0, m->gas - result.gas_left);
            else if (t.calls && !t.top)
                t.leave(*m, result);
            else if (!t.calls) {
                // CREATE's forwarded gas is not charged to the CREATE opcode.
                auto create = m->kind == EVMC_CREATE || m->kind == EVMC_CREATE2;
                t.ops.back().returned = result.gas_left - (create ? m->gas : 0);
            }
        });
        return result;
    }
    static bool destruct(evmc_host_context *ctx, const evmc_address *addr,
                         const evmc_address *beneficiary) noexcept {
        auto &t = *active;
        if (t.calls && !t.top)
            t.guard([&] {
                t.charge(320);
                auto balance = t.original.get_balance(ctx, addr);
                t.frames.back().value["calls"].push_back(
                    {{"from", hex_data({addr->bytes, 20})},
                     {"to", hex_data({beneficiary->bytes, 20})},
                     {"input", "0x"},
                     {"gas", "0x0"},
                     {"gasUsed", "0x0"},
                     {"value", qty(intx::be::unsafe::load<uint256>(balance.bytes))},
                     {"type", "SELFDESTRUCT"}});
            });
        if (t.reads)
            t.guard([&] {
                t.reads->note(to_address(*beneficiary));
                t.reads->destructed.insert(to_address(*addr));
            });
        return t.original.selfdestruct(ctx, addr, beneficiary);
    }
    static void emit(evmc_host_context *ctx, const evmc_address *addr, const uint8_t *data, size_t size,
                     const evmc_bytes32 topics[], size_t count) noexcept {
        auto &t = *active;
        if (t.logs && t.top && t.ops.size() > 1)
            ++t.log_index;
        if (t.logs && (!t.top || t.ops.size() == 1))
            t.guard([&] {
                t.charge(250 + 80 * count + 2 * size);
                auto &f = t.frames.back().value;
                auto keys = Json::array();
                for (size_t i = 0; i < count; ++i)
                    keys.push_back(hex_data({topics[i].bytes, 32}));
                const auto index = t.log_index++;
                const auto position = f.contains("calls") ? f["calls"].size() : 0;
                f["logs"].push_back({{"address", hex_data({addr->bytes, 20})},
                                     {"topics", std::move(keys)},
                                     {"data", hex_data({data, size})},
                                     {"index", t.bogota ? Json(index) : Json(qty(index))},
                                     {"position", t.bogota ? Json(position) : Json(qty(position))}});
            });
        t.original.emit_log(ctx, addr, data, size, topics, count);
    }
    static evmc_result run(evmc_vm *vm, VMContext &context, const evmc_host_interface *host,
                           evmc_host_context *ctx, Revision rev, const evmc_message *msg,
                           const uint8_t *code, size_t size) noexcept {
        auto proxy = *host;
        active->original = *host;
        proxy.call = call;
        proxy.selfdestruct = destruct;
        proxy.emit_log = emit;
        if (active->bogota && active->parity_vm) {
            // Observe the two original host results. Extra storage reads here
            // would change warming and could affect the execution being traced.
            proxy.access_storage = [](evmc_host_context *c, const evmc_address *a,
                                      const evmc_bytes32 *k) noexcept {
                auto &t = *active;
                auto access = t.original.access_storage(c, a, k);
                t.guard([&] { t.parity_vm->storage_access(access); });
                return access;
            };
            proxy.set_storage = [](evmc_host_context *c, const evmc_address *a, const evmc_bytes32 *k,
                                   const evmc_bytes32 *v) noexcept {
                auto &t = *active;
                auto status = t.original.set_storage(c, a, k, v);
                t.guard([&] { t.parity_vm->storage_write(status); });
                return status;
            };
        }
        return baseline::execute(vm, context, &proxy, ctx, rev, msg, code, size);
    }

  public:
    AccessRecorder *reads = nullptr;
    bool keep_create_target = false;
    Trace(const Transaction &tx, const Json &opts, Revision rev, TraceExecution execution)
        : reference(execution.reference), frame_usage(execution.frame_usage), revision(rev),
          bogota(execution.bogota), frame_tx(!execution.frame.empty()) {
        if (execution.opcode_gas)
            opcode_gas = std::make_unique<OpcodeGas>();
        parity = execution.parity != nullptr;
        if (parity && execution.parity->vm_trace)
            parity_vm.emplace(bogota, execution.parity->vm_budget);
        require(opts.is_object(), "expected trace options");
        auto tracer = opts.value("tracer", std::string{});
        if (tracer == "4byteTracer")
            watch_selectors(tx);
        if (tracer == "keccak256PreimageTracer")
            watch_keccak();
        // A standalone input observer needs no call tree or host proxy.
        noop = tracer == "noopTracer" || !preimages.is_null();
        named_opcode = tracer == "opcodeTracer";
        if (named_opcode)
            tracer.clear();
        if (!noop && !four && !tracer.empty() && tracer != "callTracer" && tracer != "flatCallTracer") {
            if (bogota)
                throw RpcError(-32000, "unsupported Bogota tracer");
            throw Invalid("unsupported tracer");
        }
        calls = !tracer.empty();
        auto cfg = opts.value("tracerConfig", Json::object());
        // flatCallTracer has its own filters, applied by flat_trace().
        top = noop || four || (tracer == "callTracer" && cfg.value("onlyTopCall", false));
        include_precompiles = bogota || tracer != "callTracer" || cfg.value("includePrecompiles", true);
        logs = tracer == "callTracer" && cfg.value("withLog", false);
        if (!calls) {
            auto flags = opcode_options(opts);
            stack = !flags.value("disableStack", false);
            storage = !flags.value("disableStorage", false);
            memory = flags.value("enableMemory", false);
            returndata = flags.value("enableReturnData", false);
            const auto requested = flags.value("limit", uint64_t{0});
            if (bogota || named_opcode) {
                step_cap = memory || returndata ? 64 : 4096;
                if (requested && requested <= step_cap)
                    limit = requested;
            } else
                byte_limit = requested;
        }
        if (noop || opcode_gas)
            return;
        is_create = !tx.to;
        auto hash = digest(rlp::encode_tuple(tx.sender, tx.nonce));
        contract = fixed<Address>({hash.bytes + 12, 20});
        if (calls) {
            auto to = tx.to.value_or(fixed<Address>({hash.bytes + 12, 20}));
            frames.push_back({Json{{"from", hex_data(tx.sender)},
                                   {"to", hex_data(to)},
                                   {"gas", qty(tx.gas_limit)},
                                   {"value", qty(tx.value)},
                                   {"input", hex_data(tx.data)},
                                   {"type", tx.to ? "CALL" : "CREATE"}},
                              to, 0});
        }
    }
    static Trace &install(VM &vm, const Transaction &tx, const Json &opts, Revision rev,
                          TraceExecution execution) {
        auto p = std::make_unique<Trace>(tx, opts, rev, execution);
        active = p.get();
        trace_interrupted = false;
        trace_implicit_stop = true;
        if (!p->noop)
            vm.execute = run;
        vm.add_tracer(std::move(p));
        return *active;
    }
    void check() const {
        if (failure)
            std::rethrow_exception(failure);
        TraceBudget::check();
    }
    Json take_vm_trace() { return parity_vm->take(); }
    FrameTrace frame_observer(Interpreter &exec, bool flat) {
        FrameTrace observer{exec, [this](bool rollback) { frame_logs(rollback); }, {}, {}};
        if (parity_vm) {
            observer.enter = [this](size_t i, bool precompile) {
                check();
                parity_vm->enter_frame(i, precompile);
            };
        }
        if (flat) {
            frame_calls.emplace();
            observer.returned = [this](size_t i, evmc_status_code status, std::optional<View> output) {
                check();
                auto &calls = *frame_calls;
                auto &row = calls.rows[i];
                if (output) {
                    charge(2 * output->size());
                    row["output"] = hex_data(*output);
                }
                if (status != EVMC_SUCCESS)
                    row["error"] = describe(status);
                const auto &root = frames.front().value;
                calls.ends.resize(i + 1);
                calls.ends[i] = root.contains("calls") ? root.at("calls").size() : 0;
            };
        }
        if (flat || parity_vm) {
            observer.settle = [this](size_t i, const FrameTrace::Receipt &f) {
                check();
                if (reference) {
                    if (f.gas_used < 0 || f.state_used < 0 || frame_usage.empty() ||
                        frame_usage.front() !=
                            TraceFrameUsage{f.status, uint64_t(f.gas_used), uint64_t(f.state_used)})
                        throw RpcError(-32000, "Bogota trace frame receipt mismatch");
                    frame_usage = frame_usage.subspan(1);
                }
                if (parity_vm)
                    parity_vm->settle_frame(i, int64_t(f.gas + f.state_gas), f.gas_used + f.state_used);
                if (!frame_calls)
                    return;
                charge(512 + 2 * f.input.size());
                auto &calls = *frame_calls;
                auto &row = calls.rows[i];
                row["type"] = f.is_static ? "STATICCALL" : "CALL";
                row["from"] = hex_data(f.from);
                row["to"] = hex_data(f.to);
                row["input"] = hex_data(f.input);
                row["value"] = qty(f.value);
                row["gas"] = qty(f.gas);
                row["gasUsed"] = qty(f.gas_used);
                row["stateGasReservoir"] = qty(f.state_gas);
                row["stateGasUsed"] = qty(f.state_used);
                calls.state_limit += f.state_gas;
                if (f.status == 2)
                    row["error"] = "frame skipped";
                else if (!f.status) {
                    // Gas checks can fail before entering the host. Reverts
                    // and EVM failures already supplied their exact status.
                    if (!row.contains("error"))
                        row["error"] = "out of gas";
                    calls.error = str(row.at("error"));
                }
            };
        }
        return observer;
    }
    Json parity_tree(const Transaction &tx, int64_t gas, const TransactionReceipt &receipt) {
        auto tree = result(receipt);
        // Parity reports execution gas before refunds, excluding intrinsic
        // charges. CREATE code deposit occurs after the VM returns.
        int64_t used = receipt.gas_used - (tx.gas_limit - gas);
        if (tx.to && root_gas_left)
            used = gas - *root_gas_left;
        else if (tx.to && !is_precompile(revision, *tx.to) && receipt.status == EVMC_SUCCESS)
            used = 0;
        tree["gas"] = qty(gas);
        tree["gasUsed"] = qty(std::clamp<int64_t>(used, 0, gas));
        return tree;
    }
    void set_log_index(size_t base) { log_index = base; }
    void frame_logs(bool rollback) {
        check();
        if (!logs)
            return;
        auto &root = frames.front().value;
        if (!rollback) {
            saved_logs = root.contains("logs") ? root.at("logs").size() : 0;
            saved_children = root.contains("calls") ? root.at("calls").size() : 0;
            saved_index = log_index;
            return;
        }
        if (root.contains("logs")) {
            if (saved_logs)
                root.at("logs").get_ref<Json::array_t &>().resize(saved_logs);
            else
                root.erase("logs");
        }
        if (root.contains("calls"))
            for (auto i = saved_children; i < root.at("calls").size(); ++i)
                clear_logs(root.at("calls").at(i));
        log_index = saved_index;
    }
    void watch_selectors(const Transaction &tx) {
        four = true;
        if (tx.to)
            count_selector(tx.data, *tx.to);
    }
    void watch_keccak() { preimages = Json::object(); }
    Json take_preimages() { return std::move(preimages); }
    Json take_selectors() {
        four = false;
        return std::move(selectors);
    }
    ~Trace() override {
        if (active == this) {
            active = nullptr;
            trace_implicit_stop = false;
            trace_interrupted = false;
        }
    }
    Json result(const TransactionReceipt &r, [[maybe_unused]] Json *flat_copy = nullptr) {
        if (failure)
            std::rethrow_exception(failure);
        if (opcode_gas)
            return opcode_gas->rows();
        if (noop)
            return preimages.is_null() ? Json::object() : take_preimages();
        if (four)
            return std::move(selectors);
        auto output = r.output;
        if (!calls && r.status == EVMC_SUCCESS && is_create)
            for (auto &acc : r.state_diff.modified_accounts)
                if (acc.addr == contract && acc.code)
                    output = *acc.code;
        if (calls) {
            auto &root = frames.front();
            if (r.status == EVMC_SUCCESS && !root.deployed.empty())
                output = root.deployed;
            if (!frame_tx && r.status != EVMC_SUCCESS)
                clear_logs(root.value);
            if (bogota && !frame_tx) {
                root.value["regularGasUsed"] = qty(r.block_gas_used - r.state_gas_used);
                root.value["stateGasUsed"] = qty(r.state_gas_used);
                root.value["gasRefund"] = qty(r.block_gas_used - r.gas_used);
            }
            // A failed frame may coexist with successful independent frames.
            // The aggregate call wrapper itself neither reverts nor returns data.
            creation_error(root, r.status);
            finish(root.value, r.gas_used, frame_tx ? EVMC_SUCCESS : r.status, output,
                   keep_create_target);
            // Compare the aggregate before synthesizing frame rows. Their
            // individual failures need not revert the entire transaction.
            if (reference) {
                if (!frame_usage.empty())
                    throw RpcError(-32000, "Bogota trace frame count mismatch");
                if (uint64_t(r.gas_used) != u64(reference->at("gasUsed")))
                    throw RpcError(-32000, "Bogota trace gas mismatch");
                if (root.value.contains("error") != reference->contains("error") ||
                    root.value.value("output", "0x") != reference->value("output", "0x"))
                    throw RpcError(-32000, "Bogota trace result mismatch");
            }
            if (frame_calls) {
                // A mux may request the existing aggregate callTracer as well.
                if (flat_copy) {
                    *flat_copy = root.value;
                    frame_calls->group(*flat_copy, r.state_gas_used);
                    auto clear = [](auto &self, Json &node) -> void {
                        node.erase("stateGasReservoir");
                        if (node.contains("calls"))
                            for (auto &child : node.at("calls"))
                                self(self, child);
                    };
                    clear(clear, root.value);
                } else
                    frame_calls->group(root.value, r.state_gas_used);
            }
            return std::move(root.value);
        }
        return Json{{"gas", r.gas_used},
                    {"failed", r.status != EVMC_SUCCESS},
                    {"returnValue", hex_data(output)},
                    {"structLogs", std::move(steps)}};
    }
};
} // namespace
static Json trace_tx_impl(World &world, const Header &h, History &history, const Transaction &tx,
                          const BlobParams &blobs, const Json &opts, bool apply, size_t *base,
                          const Hash &id, size_t index, TraceExecution execution,
                          bool keep_create_target, bool stop_on_invalid = false) {
    TraceBudget::check();
    TransactionProperties props{};
    if (execution.frame.empty()) {
        const StateView &view = execution.call_validation ? *execution.call_validation : world;
        // Signed replay also uses this path, so only lift the EIP-8037
        // execution cap when the call simulator explicitly requests it.
        const auto validate = execution.relaxed_call ? validate_relaxed_call : validate_transaction;
        auto valid = validate(view, h, tx, h.rev, h.gas_limit, h.gas_limit,
                              max_blob_gas_per_block(blobs));
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid)) {
            // Geth returns the completed prefix for an unexecutable
            // transaction in a rejected block. A revert still has a root.
            if (stop_on_invalid)
                return nullptr;
            throw RpcError(-32000, err->message());
        }
        props = std::get<TransactionProperties>(valid);
    }
    const auto name = opts.value("tracer", "");
    const bool mux = name == "muxTracer";
    const auto children = mux ? mux_options(opts) : Json{};
    const bool prestate = name == "prestateTracer" || children.contains("prestateTracer");
    Json capture;
    if (mux || prestate) {
        // Share one VM transition among all requested tracers. Flat traces
        // need the unfiltered call tree, including precompiles.
        Json config{{"onlyTopCall", true}};
        if (children.contains("callTracer"))
            config = children.at("callTracer");
        if (children.contains("flatCallTracer")) {
            config["onlyTopCall"] = false;
            config["includePrecompiles"] = true;
        }
        capture = {{"tracer", "callTracer"}, {"tracerConfig", std::move(config)}};
    }
    Interpreter exec;
    AccessRecorder reads(world);
    auto &trace = Trace::install(exec.vm, tx, mux || prestate ? capture : opts, h.rev, execution);
    trace.keep_create_target = keep_create_target;
    if (base)
        trace.set_log_index(*base);
    if (children.contains("4byteTracer"))
        trace.watch_selectors(tx);
    if (children.contains("keccak256PreimageTracer"))
        trace.watch_keccak();
    if (prestate) {
        trace.reads = &reads;
        // Geth samples top-level delegation before installing authorizations.
        // Record actual opcode accesses separately from the VM's bookkeeping
        // reads (including its legacy RIPEMD-160 rollback check).
        reads.note(tx.sender);
        reads.note(h.coinbase);
        reads.note(tx.to ? *tx.to : compute_create_address(tx.sender, tx.nonce));
        if (tx.to && h.rev >= Revision::PRAGUE) {
            auto code = world.get_account_code(*tx.to);
            if (is_code_delegated(code))
                reads.note(fixed<Address>({code.data() + DELEGATION_MAGIC.size(), 20}));
        }
        for (auto &auth : tx.authorization_list)
            if (auto authority = recover_authority(auth))
                reads.note(*authority);
    }
    TransactionReceipt r;
    if (!execution.frame.empty()) {
        const bool flat = execution.parity
                              ? execution.parity->trace
                              : name == "flatCallTracer" || children.contains("flatCallTracer");
        auto observer = trace.frame_observer(exec, flat);
        const StateView &view = prestate ? static_cast<const StateView &>(reads) : world;
        try {
            r = execute_frame(view, h, OrbitHashes{history}, execution.frame, h.gas_limit, h.gas_limit,
                              max_blob_gas_per_block(blobs), 0, &observer)
                    .receipt;
        } catch (...) {
            // A stopped verifier can look like a failed approval to the
            // transaction runner. Prefer the original tracer error.
            trace.check();
            throw;
        }
    } else if (execution.bogota)
        r = bogota_transition(world, h, history, tx, exec, props, execution.call_validation != nullptr);
    else
        r = transition(world, h, history, tx, h.rev, exec.vm, exec.context, props);
    world.check();
    history.check();
    trace.check();
    if (reads.failure)
        std::rethrow_exception(reads.failure);
    if (base)
        *base += r.logs.size();
    if (execution.parity) {
        // On Bogota the call tracer reports aggregate gas for transactions
        // with two gas dimensions, including independent EIP-8141 frames.
        auto tree =
            execution.bogota ? trace.result(r) : trace.parity_tree(tx, props.execution_gas_limit, r);
        auto result = parity_result(world, h, id, index, *execution.parity, r.state_diff,
                                    uint64_t(r.gas_used), std::move(tree));
        if (execution.parity->vm_trace)
            result["vmTrace"] = trace.take_vm_trace();
        if (apply)
            world.apply(r.state_diff);
        return result;
    }
    Json out;
    if (prestate) {
        if (!mux)
            return trace_state(reads, r.state_diff, opts.value("tracerConfig", Json::object()), apply);
        out["prestateTracer"] = trace_state(reads, r.state_diff, children.at("prestateTracer"), apply);
    } else if (apply)
        world.apply(r.state_diff);
    if (!mux) {
        auto result = trace.result(r);
        if (execution.bogota && name == "callTracer")
            bogota_calls(result, h.rev, opts.value("tracerConfig", Json::object()));
        return result;
    }
    if (children.contains("noopTracer"))
        out["noopTracer"] = Json::object();
    if (children.contains("4byteTracer"))
        out["4byteTracer"] = trace.take_selectors();
    if (children.contains("keccak256PreimageTracer"))
        out["keccak256PreimageTracer"] = trace.take_preimages();
    if (children.contains("callTracer") || children.contains("flatCallTracer")) {
        Json flat;
        auto tree = trace.result(r, children.contains("callTracer") ? &flat : nullptr);
        if (children.contains("flatCallTracer"))
            out["flatCallTracer"] =
                flat_trace(h, id, index, flat.is_null() ? tree : flat, children.at("flatCallTracer"));
        if (children.contains("callTracer")) {
            if (execution.bogota)
                bogota_calls(tree, h.rev, children.at("callTracer"));
            else if (children.contains("flatCallTracer"))
                filter_mux_calls(tree, h.rev, children.at("callTracer"));
            out["callTracer"] = std::move(tree);
        }
    }
    return out.is_null() ? Json::object() : std::move(out);
}

Json trace_tx(World &world, const Header &h, History &history, const Transaction &tx,
              const BlobParams &blobs, const Json &opts, bool apply, size_t *base, const Hash &id,
              size_t index, TraceExecution execution) {
    return trace_tx_impl(world, h, history, tx, blobs, opts, apply, base, id, index, execution, false);
}

// Reconstruct the pre-state of a transaction without tracing earlier calls.
// Shared by debug_traceTransaction and debug_traceCall's txIndex option.
size_t replay_prefix(World &world, const Header &h, History &history, const BlobParams &blobs,
                     std::span<const bytes> prefix) {
    auto &[vm, context] = interpreter();
    world.apply(system_call_block_start(world, h, history, h.rev, vm, context));
    history.check();
    size_t logs = 0;
    for (auto &raw : prefix) {
        TraceBudget::check();
        auto tx = signed_transaction(raw, h.rev);
        auto valid = validate_transaction(world, h, tx, h.rev, h.gas_limit, h.gas_limit,
                                          max_blob_gas_per_block(blobs));
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid))
            throw RpcError(-32000, err->message());
        auto result = transition(world, h, history, tx, h.rev, vm, context,
                                 std::get<TransactionProperties>(valid));
        history.check();
        logs += result.logs.size();
        world.apply(result.state_diff);
    }
    return logs;
}
#ifndef ETHCPP_BOGOTA
size_t replay_native_bogota(World &world, const Header &h, History &history, const BlobParams &blobs,
                            std::span<const bytes> prefix) {
    OrbitHashes orbit{history};
    world.apply(bogota_system(world, h, orbit, BEACON_ROOTS_ADDRESS,
                              {h.parent_beacon_block_root.bytes, 32}, nullptr));
    world.apply(
        bogota_system(world, h, orbit, HISTORY_STORAGE_ADDRESS, {h.parent_hash.bytes, 32}, nullptr));
    size_t logs = 0;
    const auto capacity = max_blob_gas_per_block(blobs);
    for (auto &raw : prefix) {
        TraceBudget::check();
        TransactionReceipt receipt;
        if (raw.front() == 6)
            receipt =
                execute_frame(world, h, orbit, raw, h.gas_limit, h.gas_limit, capacity, 0).receipt;
        else {
            auto tx = signed_transaction(raw, h.rev);
            auto checked =
                validate_transaction(world, h, tx, h.rev, h.gas_limit, h.gas_limit, capacity);
            world.check();
            if (auto err = std::get_if<std::error_code>(&checked))
                throw RpcError(-32000, err->message());
            receipt = bogota_transition(world, h, history, tx, interpreter(),
                                        std::get<TransactionProperties>(checked));
        }
        history.check();
        world.check();
        logs += receipt.logs.size();
        world.apply(receipt.state_diff);
    }
    return logs;
}
#endif

namespace {
Block raw_trace_block(const Json &value, const Chain &chain) {
    const auto &hex = str(value);
    require(hex.starts_with("0x"), "expected a hex-encoded block");
    // Bound pre-Osaka inputs too, before allocating the decoded buffer.
    if (hex.size() > 2 + 2 * (8u << 20))
        throw RpcError(-32005, "raw block exceeds 8 MiB");
    auto raw = unhex(hex);
    TraceBudget::check();
    try {
        // A list of tiny RLP entries can expand into millions of vector
        // elements before a malformed transaction reaches the VM. Count
        // only when the wire size could exceed the RPC item limit.
        constexpr size_t limit = 65536;
        if (raw.size() > limit) {
            auto count = [](View entries) {
                for (size_t n = 0; !entries.empty(); ++n) {
                    if (n == limit)
                        throw RpcError(-32005, "too many raw block entries");
                    take(entries);
                }
            };
            auto fields = single_list(raw);
            take(fields); // Header
            count(sublist(fields));
            take(fields); // Ommers are already limited by Block::decode.
            if (!fields.empty())
                count(sublist(fields));
        }
        return Block::decode(raw, chain);
    } catch (const Invalid &e) {
        throw RpcError(-32000, std::string("could not decode block: ") + e.what());
    }
}

void check_raw_trace(Database &db, const Header &parent, const Block &block) {
    const auto &h = block.h;
    if (parent.number < db.state_floor)
        throw RpcError(-32000, "parent state unavailable");
    // Match Reth's raw-header bounds. A stored header already passed
    // consensus, including exceptional gas limit changes at London.
    require(h.number - 1 == parent.number, "block number does not match parent");
    require(uint64_t(h.timestamp) >= uint64_t(parent.timestamp), "block timestamp precedes parent");
    if (!db.has(h.hash)) {
        const auto gas = uint64_t(parent.gas_limit);
        require(uint64_t(h.gas_limit) <= std::max(gas + gas / 1024, rpc_gas_budget()),
                "block gas limit exceeds parent and RPC limits");
    }
    // A known header does not authenticate the independently supplied body.
    if (ordered_root(block.txs) != h.tx_root)
        throw RpcError(-32000, "transactions root mismatch");
    if (h.rev >= Revision::SHANGHAI && withdrawal_root(h.withdrawals) != h.withdrawal_root)
        throw RpcError(-32000, "withdrawals root mismatch");
    TraceBudget::check();
}
} // namespace

#ifdef ETHCPP_BOGOTA
// LEVM follows Geth's callTracer and clears the target on a failed creation.
// Erigon records it on entry for Otterscan. Supplement only those addresses
// and keep LEVM's result, checking the observer against the same call paths.
static bool missing_create_target(const Json &frame) {
    TraceBudget::check();
    if (!frame.contains("to") && (frame.at("type") == "CREATE" || frame.at("type") == "CREATE2"))
        return true;
    auto calls = frame.find("calls");
    return calls != frame.end() && std::any_of(calls->begin(), calls->end(), missing_create_target);
}

static void restore_create_targets(Json &frame, const Json &observed) {
    TraceBudget::check();
    const auto children = [](const Json &row) {
        return row.contains("calls") ? row.at("calls").size() : 0;
    };
    if (frame.at("type") != observed.at("type") || frame.at("from") != observed.at("from") ||
        children(frame) != children(observed))
        throw RpcError(-32000, "Bogota trace call path mismatch");
    if (!frame.contains("to") && (frame.at("type") == "CREATE" || frame.at("type") == "CREATE2")) {
        if (!frame.contains("error") || !observed.contains("error") || !observed.contains("to") ||
            frame.at("input") != observed.at("input") || frame.at("value") != observed.at("value") ||
            frame.value("output", "0x") != observed.value("output", "0x"))
            throw RpcError(-32000, "Bogota trace creation mismatch");
        frame["to"] = observed.at("to");
    } else if (frame.value("to", "") != observed.value("to", ""))
        throw RpcError(-32000, "Bogota trace recipient mismatch");
    for (size_t i = 0; i < children(frame); ++i)
        restore_create_targets(frame.at("calls").at(i), observed.at("calls").at(i));
}
#endif

// Otterscan lists frames in entry order. Our call tree already places a
// SELFDESTRUCT at the end of its enclosing call, after any child calls.
static Json otterscan_trace(Json &root, bool operations) {
    auto result = Json::array();
    std::vector<std::pair<Json *, size_t>> stack{{&root, 0}};
    while (!stack.empty()) {
        TraceBudget::check();
        auto [frame, depth] = stack.back();
        stack.pop_back();
        if (auto calls = frame->find("calls"); calls != frame->end())
            for (auto it = calls->rbegin(); it != calls->rend(); ++it)
                stack.emplace_back(&*it, depth + 1);
        const auto &type = frame->at("type");
        // Erigon records these on entry, including attempts that revert.
        // The transaction itself is never an internal operation.
        unsigned operation = 0;
        if (operations) {
            if (depth == 0)
                continue;
            if (type == "SELFDESTRUCT")
                operation = 1;
            else if (type == "CREATE")
                operation = 2;
            else if (type == "CREATE2")
                operation = 3;
            else if (type != "CALL" || frame->at("value") == "0x0")
                continue;
        }
        auto &entry = result.emplace_back(Json::object());
        entry["from"] = std::move(frame->at("from"));
        entry["to"] = frame->contains("to") ? std::move(frame->at("to")) : Json(hex_data(Address{}));
        if (operations) {
            entry["type"] = operation;
            entry["value"] = std::move(frame->at("value"));
            continue;
        }
        entry["type"] = type;
        entry["depth"] = depth;
        entry["value"] = type == "STATICCALL" || type == "DELEGATECALL"
                             ? Json(nullptr)
                             : std::move(frame->at("value"));
        for (auto key : {"input", "output"})
            entry[key] = frame->contains(key) ? std::move(frame->at(key)) : Json("0x");
    }
    return result;
}

Json Node::trace_past(std::string_view method, const Json &params) {
    std::optional<StoragePage> page;
    const bool roots = method == "debug_intermediateRoots";
    const bool bad = method == "debug_traceBadBlock";
    const bool account_info = method == "debug_accountInfoAt";
    const bool account = account_info || method == "debug_accountAt";
    Address address{};
    uint64_t index = 0;
    const bool summary = opcode_gas_method(method);
    const bool revert_data = method == "ots_getTransactionError";
    const bool operations = method == "ots_getInternalOperations";
    const bool otterscan = revert_data || operations || method == "ots_traceTransaction";
    const bool keep_create_target = otterscan && !revert_data;
    if (method == "debug_storageRangeAt")
        page.emplace(params);
    else if (account) {
        require(params.size() == 3, "expected block, transaction index and address");
        index = params[1].is_number_unsigned() ? params[1].get<uint64_t>() : rpc_index(params[1]);
        address = state_address(params[2]);
    } else if (summary || otterscan)
        require(params.size() == 1, "expected one block or transaction");
    else
        require(!params.empty() && params.size() <= 2, "expected block or transaction and options");
    const bool supplied = method == "debug_traceBlock";
    auto opts = params.size() == 2 && !((supplied || roots || bad) && params.at(1).is_null())
                    ? params.at(1)
                    : Json::object();
    if (otterscan)
        opts = {{"tracer", "callTracer"}, {"tracerConfig", {{"onlyTopCall", revert_data}}}};
    TraceBudget request(opts);
    if (roots)
        opts = {{"tracer", "noopTracer"}};
    if (supplied || bad)
        request.raw_block();
    const bool one = otterscan || method == "debug_traceTransaction" ||
                     method == "trace_transactionOpcodeGas";
    const bool state_query = page || account;
    const bool pending =
        (state_query || method == "debug_traceBlockByNumber" || method == "trace_blockOpcodeGas") &&
        params.at(0) == "pending";
    Hash id{}, wanted_tx{};
    std::optional<Block> rejected;
    if (one) {
        wanted_tx = otterscan ? rpc_hash(params.at(0)) : field<Hash>(params.at(0));
        id = db.transaction_block(wanted_tx);
    } else if (roots || bad) {
        id = rpc_hash(params.at(0));
        if (bad || !db.has(id)) {
            rejected = db.bad_block(id);
            if (!rejected)
                throw RpcError(-32000, (bad ? "bad block " : "block ") + hex_data(id) + " not found");
        } else if (!db.body_available(id))
            throw RpcError(-32000, "block body unavailable");
    } else if (method == "debug_traceBlockByHash")
        id = field<Hash>(params.at(0));
    else if (!pending && !supplied)
        id = resolve_tag(params.at(0));
    if (!pending && !supplied && !roots && !bad && !db.has(id)) {
        if (operations)
            return Json::array();
        if (otterscan || (summary && one))
            return nullptr;
        if (summary || account) {
            const auto &tag = params.at(0);
            auto value = tag.contains("blockNumber") ? qty(u64(tag.at("blockNumber")))
                         : tag.contains("blockHash") ? str(tag.at("blockHash"))
                                                     : str(tag);
            if (value.size() == 66)
                value = (tag.is_object() && tag.value("requireCanonical", false) ? "canonical hash "
                                                                                 : "hash ") +
                        value;
            throw RpcError(-32001, "block not found: " + value);
        }
        throw RpcError(-32000, one ? "transaction not found" : "block not found");
    }
    if ((state_query || summary || otterscan) && !pending && db.header(id).number && !db.body_available(id))
        throw RpcError(-32000, "block body unavailable");
    // Replay from the parent. The candidate post-state already includes
    // the entire pool prefix and would apply its transactions twice.
    auto block = rejected  ? std::move(*rejected)
                 : supplied  ? raw_trace_block(params.at(0), db.chain)
                 : pending ? pending_block().block
                           : db.block(id);
    auto &h = block.h;
    auto finish = [&](Json rows) {
        // Reth's Otterscan API exposes only the outer REVERT bytes.
        // A successful RETURN, an exceptional halt and a caught child
        // revert all have an empty transaction error.
        if (revert_data)
            return TraceBudget::finish(rows.value("error", "") == "execution reverted"
                                           ? rows.value("output", "0x")
                                           : "0x");
        if (otterscan)
            return TraceBudget::finish(otterscan_trace(rows, operations));
        if (summary) {
            if (one)
                rows = OpcodeGas::transaction(wanted_tx, std::move(rows));
            else
                rows = Json{{"blockHash", hex_data(h.hash)},
                            {"blockNumber", h.number},
                            {"transactions", std::move(rows)}};
        }
        return TraceBudget::finish(std::move(rows));
    };
    if (summary && !h.number)
        return finish(Json::array());
    if (account && index >= block.txs.size())
        throw RpcError(-32602, "tx_index " + std::to_string(index) + " out of bounds for block with " +
                                   std::to_string(block.txs.size()) + " transactions");
    if (!h.number)
        throw RpcError(-32000, "genesis is not traceable");
    auto rules = db.chain.at(h.timestamp);
    if (rules.bogota)
        request.bogota();
    if ((supplied || roots || bad) && !db.has(h.parent_hash))
        throw RpcError(-32000, "parent block not found");
    auto parent = db.header(h.parent_hash);
    if (otterscan || state_query || roots || bad)
        require_retained_state(parent);
    if (supplied || rejected)
        check_raw_trace(db, parent, block);
    h.parent_timestamp = parent.timestamp;
    if (h.excess_blob_gas)
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    if (h.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    auto store = db.state();
    World world(store, parent.state_root);
    auto history = db.history(parent);
    if ((roots || bad) && db.chain.dao_block && uint64_t(h.number) == *db.chain.dao_block)
        apply_dao(world);
    // Reth's account methods include the indexed transaction, whereas
    // storageRangeAt stops just before it. Neither applies block rewards.
    size_t start = account ? size_t(index) + 1 : 0;
    auto read_state = [&]() -> Json {
        if (page)
            return page->read(store, world.commit());
        if (account_info) {
            // No storage root is required, so avoid rebuilding the trie.
            const auto data = world.get_account(address).value_or(Record{}.info);
            const auto code = world.get_account_code(address);
            world.check();
            return {{"balance", qty(data.balance)}, {"nonce", qty(data.nonce)}, {"code", hex_data(code)}};
        }
        const auto record = world.account_record(address);
        if (!record)
            return nullptr;
        return {{"balance", qty(record->info.balance)},
                {"nonce", qty(record->info.nonce)},
                {"codeHash", hex_data(record->info.code_hash)},
                {"storageRoot", hex_data(record->storage)}};
    };
    if (page) {
        if (page->index && page->index >= block.txs.size())
            throw RpcError(-32000, "transaction index out of range");
        start = page->index;
    }
    if (one)
        while (start < block.txs.size() && transaction_id(block.txs[start]) != wanted_tx)
            ++start;
    size_t prior_logs = 0;
    TraceBudget::check();
    const auto prefix = std::span{block.txs}.first(start);
#ifdef ETHCPP_BOGOTA
    Json reference;
#endif
    if (rules.bogota) {
#ifdef ETHCPP_BOGOTA
        if (roots) {
            // Run LEVM block-start calls just once. Each signed item then
            // executes on the preceding private trie, before finalization.
            Block initial;
            initial.h = h;
            replay_bogota_prefix(store, parent.state_root, world, history, initial, 0, rules.blob);
            auto root = world.checkpoint();
            Json result = nullptr;
            auto remaining = TraceBudget::response_limit();
            for (const auto &raw : block.txs) {
                TraceBudget::check();
                auto item = trace_bogota_item(store, history, root, h, rules.blob, raw, {}, nullptr);
                world.apply(item.second);
                root = world.checkpoint();
                result.push_back(hex_data(root));
                TraceBudget::charge(remaining, result.back());
            }
            return TraceBudget::finish(std::move(result));
        }
        if (state_query) {
            replay_bogota_prefix(store, parent.state_root, world, history, block, start, rules.blob);
            return TraceBudget::finish(read_state());
        }
        if (one && start == block.txs.size())
            throw RpcError(-32000, "transaction not found");
        auto tree = trace_bogota(store, history, parent.state_root, block, rules.blob, opts, nullptr,
                                 one ? std::optional{start} : std::nullopt, summary);
        if (!keep_create_target || !missing_create_target(tree))
            return finish(std::move(tree));
        reference = std::move(tree);
        Block prior;
        prior.h = h;
        prior.txs.assign(prefix.begin(), prefix.end());
        replay_bogota_prefix(store, parent.state_root, world, history, prior, start, rules.blob);
#else
        prior_logs = replay_native_bogota(world, h, history, rules.blob, prefix);
#endif
    } else
        prior_logs = replay_prefix(world, h, history, rules.blob, prefix);
    if (state_query)
        return TraceBudget::finish(read_state());
    auto results = Json::array();
    size_t budget = TraceBudget::response_limit();
    if (!one) {
        const auto punctuation = block.txs.empty() ? 2 : block.txs.size() + 1;
        if (budget < punctuation)
            throw RpcError(-32000, "block trace exceeds response budget");
        budget -= punctuation;
    }
    for (size_t i = start; i < block.txs.size(); ++i) {
        auto &raw = block.txs[i];
        auto hash = transaction_id(raw);
        Transaction tx{};
        TraceExecution execution{.bogota = rules.bogota, .opcode_gas = summary};
        if (rules.bogota && raw.front() == 6) {
            auto info = frame_info(raw, &h);
            tx.to = tx.sender = info.sender;
            tx.gas_limit = int64_t(info.gas);
            execution.frame = raw;
        } else
            tx = signed_transaction(raw, h.rev);
#ifdef ETHCPP_BOGOTA
        if (!reference.is_null())
            execution.reference = &reference;
#endif
        auto item = trace_tx_impl(world, h, history, tx, rules.blob, opts, !one, &prior_logs, hash,
                                  i, execution, keep_create_target, roots && rejected.has_value());
        if (roots) {
            if (item.is_null())
                break;
            results.push_back(hex_data(world.checkpoint()));
            TraceBudget::charge(budget, results.back());
            continue;
        }
#ifdef ETHCPP_BOGOTA
        if (!reference.is_null()) {
            restore_create_targets(reference, item);
            return finish(std::move(reference));
        }
#endif
        if (opts.value("tracer", "") == "flatCallTracer")
            item = flat_trace(h, hash, i, item, opts.value("tracerConfig", Json::object()));
        if (one)
            return finish(std::move(item));
        if (summary)
            results.push_back(OpcodeGas::transaction(hash, std::move(item)));
        else
            results.push_back({{"txHash", hex_data(hash)}, {"result", std::move(item)}});
        TraceBudget::charge(budget, results.back());
    }
    if (one)
        throw RpcError(-32000, "transaction not found");
    if (roots && results.empty())
        return TraceBudget::finish(nullptr);
    if (summary)
        return finish(std::move(results));
    TraceBudget::check();
    return results;
}
} // namespace eth
