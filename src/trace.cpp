#include <test/state/system_contracts.hpp>
#include "trace.hpp"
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
extern thread_local bool trace_implicit_stop;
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
void finish(Json &frame, int64_t used, evmc_status_code status, View out) {
    frame["gasUsed"] = qty(used);
    if (!out.empty())
        frame["output"] = hex_data(out);
    if (status != EVMC_SUCCESS) {
        if (!frame.contains("error"))
            frame["error"] = describe(status);
        if (status == EVMC_REVERT) {
            auto reason = revert_reason(out);
            if (reason.starts_with("execution reverted: "))
                frame["revertReason"] = reason.substr(20);
        }
        if (frame.at("type") == "CREATE" || frame.at("type") == "CREATE2")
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
class Trace final : public Tracer {
    struct Op {
        View code;
        int64_t gas = 0, returned = 0;
        Address address;
        size_t index = SIZE_MAX;
        int opcode = -1, height = 0;
        std::string key;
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
    std::vector<Op> ops;
    std::vector<Call> frames;
    Json steps = Json::array();
    std::map<Address, Json> slots;
    std::exception_ptr failure;
    Address contract{};
    bool is_create = false, four = false;
    Revision revision{};
    Json selectors = Json::object();
    void count_selector(View data, Address to) {
        if (data.size() < 4 || is_precompile(revision, to))
            return;
        auto key = hex_data(data.substr(0, 4)) + "-" + std::to_string(data.size() - 4);
        if (!selectors.contains(key))
            charge(80);
        selectors[key] = selectors.value(key, 0) + 1;
    }
    bool calls, top, logs, stack, storage, memory, returndata, include_precompiles;
    bool bogota = false, frame_tx = false;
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
        if (!last.key.empty() && loaded) {
            auto &values = slots[last.address];
            values[last.key] = hex_data(intx::be::store<Bytes32>(*loaded));
            charge(160 * values.size());
            row["storage"] = values;
        }
        last.key.clear();
        last.returned = 0;
    }
    void on_execution_start(Revision, const evmc_message &m, bytes_view code) noexcept override {
        guard([&] {
            auto addr = fixed<Address>({m.recipient.bytes, 20});
            ops.emplace_back().code = code;
            ops.back().address = addr;
            if (calls && (!top || m.depth == 0))
                frames.back().addr = addr;
        });
    }
    // A failed endowment check returns to the caller before Host::call.
    // Reconstruct only this branch, without touching storage or warming the
    // prospective recipient. Gas is forwarded after memory and initcode cost.
    void create_attempt(const Op &op, uint8_t byte, const uint256 *s, int height, int64_t gas,
                        const ExecutionState &st) {
        auto create2 = byte == 0xf5;
        auto cost = instr::gas_costs[st.rev][byte];
        if (cost < 0 || st.in_static_mode() || height < (create2 ? 4 : 3) || !*s || gas < cost ||
            (st.rev < Revision::OSAKA && st.msg->depth >= 1024))
            return;
        if (intx::be::load<uint256>(st.host.get_balance(st.msg->recipient)) >= *s)
            return;
        if (s[-2] > (32u << 20) || (s[-2] && s[-1] > (32u << 20)))
            return;
        auto size = size_t(s[-2]), offset = size ? size_t(s[-1]) : 0;
        if (st.rev >= Revision::SHANGHAI &&
            size > (st.rev >= Revision::AMSTERDAM ? MAX_INITCODE_SIZE_AMSTERDAM : MAX_INITCODE_SIZE))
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
        if (reads) {
            auto target =
                create2 ? compute_create2_address(op.address, intx::be::store<Bytes32>(s[-3]), data)
                        : compute_create_address(op.address, st.host.get_nonce(st.msg->recipient));
            reads->note(target);
        }
        if (!top) {
            frames.back().value["calls"].push_back({{"type", create2 ? "CREATE2" : "CREATE"},
                                                    {"from", hex_data(op.address)},
                                                    {"input", hex_data(data)},
                                                    {"value", qty(*s)},
                                                    {"gas", qty(gas)},
                                                    {"gasUsed", "0x0"},
                                                    {"error", "insufficient balance for transfer"}});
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
        if (byte == 0x54 || byte == 0x55) {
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
            auto &op = ops.back();
            uint8_t byte = pc < op.code.size() ? op.code[pc] : 0;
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
            if (steps.size() >= limit) {
                op.index = SIZE_MAX;
                return;
            }
            if (steps.size() >= step_cap)
                throw RpcError(-32000, "trace exceeds step budget");
            op.opcode = byte;
            op.index = steps.size();
            op.gas = gas;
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
            if (memory && st.memory.size()) {
                charge(3 * st.memory.size());
                auto words = Json::array();
                for (size_t n = st.memory.size(); n >= 32; n -= 32)
                    words.push_back(hex_data({st.memory.end() - n, 32}));
                row["memory"] = std::move(words);
            }
            if (returndata && !st.memory.return_data().empty()) {
                charge(2 * st.memory.return_data().size());
                row["returnData"] = hex_data(st.memory.return_data());
            }
            if (st.gas_refund > 0)
                row["refund"] = st.gas_refund;
            if (storage && (byte == 0x54 || byte == 0x55) && height >= (byte == 0x54 ? 1 : 2)) {
                auto key = hex_data(intx::be::store<Bytes32>(*s));
                if (byte == 0x54)
                    op.key = key;
                else {
                    auto &values = slots[op.address];
                    values[key] = hex_data(intx::be::store<Bytes32>(s[-1]));
                    charge(160 * values.size());
                    row["storage"] = values;
                }
            }
            steps.push_back(std::move(row));
        });
    }
    void on_execution_end(const evmc_result &r) noexcept override {
        guard([&] {
            pending.reset();
            auto &last = ops.back();
            if (!calls) {
                settle(last, r.gas_left);
                if (bogota && last.index != SIZE_MAX && r.status_code == EVMC_REVERT &&
                    last.opcode == 0xfd)
                    steps.at(last.index)["error"] = "RevertOpcode";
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
        finish(child.value, m.gas - r.gas_left, r.status_code, output);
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
            if (t.calls && !t.top)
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
        return baseline::execute(vm, context, &proxy, ctx, rev, msg, code, size);
    }

  public:
    AccessRecorder *reads = nullptr;
    Trace(const Transaction &tx, const Json &opts, Revision rev, TraceExecution execution)
        : revision(rev), bogota(execution.bogota), frame_tx(!execution.frame.empty()) {
        require(opts.is_object(), "expected trace options");
        auto tracer = opts.value("tracer", std::string{});
        if (tracer == "4byteTracer")
            watch_selectors(tx);
        if (!four && !tracer.empty() && tracer != "callTracer" && tracer != "flatCallTracer") {
            if (bogota)
                throw RpcError(-32000, "unsupported Bogota tracer");
            throw Invalid("unsupported tracer");
        }
        calls = !tracer.empty();
        auto cfg = opts.value("tracerConfig", Json::object());
        // flatCallTracer has its own filters, applied by flat_trace().
        top = four || (tracer == "callTracer" && cfg.value("onlyTopCall", false));
        include_precompiles = bogota || tracer != "callTracer" || cfg.value("includePrecompiles", true);
        logs = tracer == "callTracer" && cfg.value("withLog", false);
        stack = !opts.value("disableStack", false);
        storage = !opts.value("disableStorage", false);
        memory = opts.value("enableMemory", false);
        returndata = opts.value("enableReturnData", false);
        if (bogota && !calls) {
            step_cap = memory || returndata ? 64 : 4096;
            const auto requested = opts.value("limit", uint64_t{0});
            if (requested && requested <= step_cap)
                limit = requested;
        }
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
        trace_implicit_stop = true;
        vm.execute = run;
        vm.add_tracer(std::move(p));
        return *active;
    }
    void check() const {
        if (failure)
            std::rethrow_exception(failure);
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
    Json take_selectors() {
        four = false;
        return std::move(selectors);
    }
    ~Trace() override {
        if (active == this) {
            active = nullptr;
            trace_implicit_stop = false;
        }
    }
    Json result(const TransactionReceipt &r) {
        if (failure)
            std::rethrow_exception(failure);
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
            finish(root.value, r.gas_used, frame_tx ? EVMC_SUCCESS : r.status, output);
            return std::move(root.value);
        }
        return Json{{"gas", r.gas_used},
                    {"failed", r.status != EVMC_SUCCESS},
                    {"returnValue", hex_data(output)},
                    {"structLogs", std::move(steps)}};
    }
};
} // namespace
Json trace_tx(World &world, const Header &h, History &history, const Transaction &tx,
              const BlobParams &blobs, const Json &opts, bool apply, size_t *base, const Hash &id,
              size_t index, TraceExecution execution) {
    TransactionProperties props{};
    if (execution.frame.empty()) {
        const StateView &view = execution.call_validation ? *execution.call_validation : world;
        auto valid = validate_transaction(view, h, tx, h.rev, h.gas_limit, h.gas_limit,
                                          max_blob_gas_per_block(blobs));
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid))
            throw RpcError(-32000, err->message());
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
    if (base)
        trace.set_log_index(*base);
    if (children.contains("4byteTracer"))
        trace.watch_selectors(tx);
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
#ifndef ETHCPP_BOGOTA
    if (!execution.frame.empty()) {
        FrameTrace observer{exec, [&](bool rollback) { trace.frame_logs(rollback); }};
        const StateView &view = prestate ? static_cast<const StateView &>(reads) : world;
        r = execute_frame(view, h, OrbitHashes{history}, execution.frame, h.gas_limit, h.gas_limit,
                          max_blob_gas_per_block(blobs), 0, &observer)
                .receipt;
    } else if (execution.bogota)
        r = bogota_transition(world, h, history, tx, exec, props, execution.call_validation != nullptr);
    else
#endif
        r = transition(world, h, history, tx, h.rev, exec.vm, exec.context, props);
    world.check();
    history.check();
    trace.check();
    if (reads.failure)
        std::rethrow_exception(reads.failure);
    if (base)
        *base += r.logs.size();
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
    if (children.contains("4byteTracer"))
        out["4byteTracer"] = trace.take_selectors();
    if (children.contains("callTracer") || children.contains("flatCallTracer")) {
        auto tree = trace.result(r);
        if (children.contains("flatCallTracer"))
            out["flatCallTracer"] = flat_trace(h, id, index, tree, children.at("flatCallTracer"));
        if (children.contains("callTracer")) {
            if (execution.bogota)
                bogota_calls(tree, h.rev, children.at("callTracer"));
            else if (children.contains("flatCallTracer"))
                filter_mux_calls(tree, h.rev, children.at("callTracer"));
            out["callTracer"] = std::move(tree);
        }
    }
    if (out.dump().size() > (32u << 20))
        throw RpcError(-32000, "mux trace exceeds response budget");
    return out.is_null() ? Json::object() : std::move(out);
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

Json Node::trace_past(std::string_view method, const Json &params) {
    require(!params.empty() && params.size() <= 2, "expected block or transaction and options");
    auto opts = params.size() == 2 ? params.at(1) : Json::object();
    bool one = method == "debug_traceTransaction";
    Hash id{}, wanted_tx{};
    if (one) {
        wanted_tx = field<Hash>(params.at(0));
        id = db.transaction_block(wanted_tx);
    } else if (method == "debug_traceBlockByHash")
        id = field<Hash>(params.at(0));
    else
        id = resolve_tag(params.at(0));
    if (!db.has(id))
        throw RpcError(-32000, one ? "transaction not found" : "block not found");
    auto block = db.block(id);
    auto &h = block.h;
    if (!h.number)
        throw RpcError(-32000, "genesis is not traceable");
    auto rules = db.chain.at(h.timestamp);
    auto parent = db.header(h.parent_hash);
    h.parent_timestamp = parent.timestamp;
    if (h.excess_blob_gas)
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    if (h.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    auto store = db.state();
    World world(store, parent.state_root);
    auto history = db.history(parent);
    size_t start = 0;
    if (one)
        while (start < block.txs.size() && transaction_id(block.txs[start]) != wanted_tx)
            ++start;
    size_t prior_logs = 0;
    const auto prefix = std::span{block.txs}.first(start);
    if (rules.bogota) {
#ifdef ETHCPP_BOGOTA
        if (one && start == block.txs.size())
            throw RpcError(-32000, "transaction not found");
        return trace_bogota(store, history, parent.state_root, block, rules.blob, opts, nullptr,
                            one ? std::optional{start} : std::nullopt);
#else
        prior_logs = replay_native_bogota(world, h, history, rules.blob, prefix);
#endif
    } else
        prior_logs = replay_prefix(world, h, history, rules.blob, prefix);
    auto results = Json::array();
    size_t budget = 32u << 20;
    for (size_t i = start; i < block.txs.size(); ++i) {
        auto &raw = block.txs[i];
        auto hash = transaction_id(raw);
        Transaction tx{};
        TraceExecution execution{.bogota = rules.bogota};
        if (rules.bogota && raw.front() == 6) {
            auto info = frame_info(raw, &h);
            tx.to = tx.sender = info.sender;
            tx.gas_limit = int64_t(info.gas);
            execution.frame = raw;
        } else
            tx = signed_transaction(raw, h.rev);
        auto item =
            trace_tx(world, h, history, tx, rules.blob, opts, !one, &prior_logs, hash, i, execution);
        if (opts.value("tracer", "") == "flatCallTracer")
            item = flat_trace(h, hash, i, item, opts.value("tracerConfig", Json::object()));
        if (one)
            return item;
        auto size = item.dump().size();
        if (size > budget)
            throw RpcError(-32000, "block trace exceeds response budget");
        budget -= size;
        results.push_back({{"txHash", hex_data(hash)}, {"result", std::move(item)}});
    }
    if (one)
        throw RpcError(-32000, "transaction not found");
    return results;
}
} // namespace eth
