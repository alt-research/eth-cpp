#include "frame.hpp"
#include "bogota.hpp"
#include "interpreter.hpp"
#include "orbit_evm.hpp"
#include <evmone/constants.hpp>
#include <evmone/create_address.hpp>
#include <evmone/instructions.hpp>
#include <openssl/evp.h>
#include <test/state/host.hpp>
#include <test/state/system_contracts.hpp>
#include <test/state/precompiles_libsecp256k1.hpp>

namespace eth {
evmc_status_code charge_frame_sender(uint64_t nonce, bool empty, int64_t &state_gas) noexcept {
    // The sender's nonce can change between transaction admission and APPROVE.
    if (nonce == UINT64_MAX)
        return EVMC_FAILURE;
    if (empty) {
        if (state_gas < NEW_ACCOUNT_STATE_GAS)
            return EVMC_OUT_OF_GAS;
        state_gas -= NEW_ACCOUNT_STATE_GAS;
    }
    return EVMC_SUCCESS;
}

namespace {
constexpr auto secp = 0x81a1_address;
constexpr auto sphincs = 0x81a3_address;
constexpr auto expiry = 0x81413f0cf12e9b6a49b1d0439e081c577d57ffff_address;
constexpr auto default_account = 0x8141_address;
constexpr auto factory = 0x4e59b44847b379578588920ca78fbf26c0b4956c_address;
constexpr auto rev = Revision::AMSTERDAM;
constexpr unsigned verify = 1, sender_mode = 2, proof_mode = 3;
constexpr unsigned approve_pay = 1, approve_exec = 2, approve_both = 3, atomic = 4;
constexpr uint64_t gas_cap = 1 << 24;
bool verifier(const Address &a) {
    return a == secp || a == sphincs;
}
bool zero(View b) {
    return std::all_of(b.begin(), b.end(), [](auto c) { return !c; });
}

struct Frame {
    uint64_t mode, flags, gas, state;
    Address target;
    bool explicit_target;
    uint256 value;
    bytes data;
    size_t claim = 0;
};
struct FrameTx {
    FrameInfo info{};
    std::array<uint8_t, 40> hash;
    std::vector<Frame> frames;
    std::vector<Hash> blobs;
    uint64_t floor = 12000, state = 0;
    uint256 fee, priority, blob_fee, max_cost;
    size_t prefix() const;
    // The fee budget covers both grants. The block limits each separately.
    bool fits(uint64_t limit) const { return state <= limit && info.gas - state <= limit; }
};

// Public pool policy is deliberately separate from consensus validity.
size_t FrameTx::prefix() const {
    size_t n = 0;
    while (n < frames.size() && frames[n].mode == proof_mode) {
        require(frames[n].explicit_target && verifier(frames[n].target), "non-protocol pool proof");
        ++n;
    }
    if (n < frames.size() && frames[n].mode == verify && frames[n].explicit_target &&
        frames[n].target == expiry)
        ++n;
    if (n < frames.size() && frames[n].mode == 0) {
        const auto &f = frames[n++];
        const View data{f.data};
        require(!f.flags && f.explicit_target && f.target == factory && data.size() >= 32 &&
                    compute_create2_address(factory, fixed<Bytes32>(data.substr(0, 32)),
                                            data.substr(32)) == info.sender,
                "invalid pool deployment");
    }
    require(n < frames.size() && frames[n].mode == verify && frames[n].flags == approve_both &&
                frames[n].target == info.sender,
            "missing sender approval in pool prefix");
    uint64_t gas = 0, state_gas = 0;
    for (size_t i = 0; i <= n; ++i) {
        gas += frames[i].gas;
        state_gas += frames[i].state;
    }
    require(gas <= 100000 && state_gas <= 500000, "pool verification gas");
    for (size_t i = n + 1; i < frames.size(); ++i)
        require(frames[i].mode != verify, "late verification frame");
    return n + 1;
}

// EIP-8141 signs the length of each proof, not its contents. Retain the exact
// canonical RLP for all other fields. The trie still commits to the wire bytes.
FrameTx decode_frame(View raw, const BlockInfo *h) {
    require(!raw.empty() && raw.front() == 6, "missing frame type");
    FrameTx t{};
    auto &info = t.info;
    auto body = single_list(raw.substr(1));
    const auto fields = body;
    require(rlp::decode(body, info.chain) && sublist(body).empty() &&
                rlp::decode_multi(body, info.nonce, info.sender) && info.nonce != UINT64_MAX,
            "bad frame transaction prefix");
    bytes preimage{fields.substr(0, fields.size() - body.size())};
    auto frames = sublist(body);
    require(!frames.empty() && frames.size() <= gas_cap / 48, "frame list size");
    info.intrinsic = 12000;
    uint64_t budget = 0;
    bytes elided;
    bool batch = false, proofs = true, has_expiry = false;
    while (!frames.empty()) {
        require(t.frames.size() < 64, "too many frames");
        auto &f = t.frames.emplace_back();
        const auto prior = frames;
        auto v = sublist(frames);
        auto encoded = prior.substr(0, prior.size() - frames.size());
        bytes target;
        require(rlp::decode_multi(v, f.mode, f.flags, target) && f.mode <= proof_mode && f.flags <= 7,
                "frame mode, flags or target");
        f.explicit_target = !target.empty();
        f.target = f.explicit_target ? fixed<Address>(target) : info.sender;
        auto limits = sublist(v);
        require(rlp::decode_multi(limits, f.gas, f.state) && limits.empty() && f.gas <= gas_cap &&
                    f.state <= UINT32_MAX && rlp::decode_multi(v, f.value, f.data) && v.empty(),
                "bad frame budgets, value or data");
        require(f.mode == sender_mode || !f.value, "non-sender frame value");
        require(!(f.flags & approve_exec) || f.target == info.sender, "execution approval target");
        const bool continued = f.flags & atomic;
        require(!(batch || continued) || (f.mode != verify && !(f.flags & approve_both)),
                "batch verification or approval");
        batch = continued;
        if (f.mode == verify && f.explicit_target && f.target == expiry) {
            require(!has_expiry && !f.flags && !f.state && f.data.size() == 8, "expiry frame");
            has_expiry = true;
            info.deadline = intx::be::unsafe::load<uint64_t>(f.data.data());
        }

        t.floor += 64 * encoded.size();
        budget += f.gas;
        t.state += f.state;
        size_t literal = f.data.size();
        if (f.mode == proof_mode) {
            require(proofs && !f.flags && !f.state && f.data.size() >= 66, "invalid proof frame");
            const auto k = f.data[0], m = f.data[1];
            f.claim = literal = 2 + k + m;
            require(k >= 32 && k <= 64 && m >= 32 && m <= 64 && f.claim <= f.data.size() &&
                        !zero(View{f.data}.substr(2, k)),
                    "invalid claim");
            uint32_t length = static_cast<uint32_t>(f.data.size() - f.claim);
            if (f.explicit_target && verifier(f.target))
                t.floor -= 16 * length;
            bytes claim = f.data.substr(0, f.claim);
            for (auto bits : {24, 16, 8, 0})
                claim.push_back(uint8_t(length >> bits));
            elided +=
                list(rlp::encode(f.mode) + rlp::encode(uint64_t{0x40}) + rlp::encode(target) +
                     rlp::encode_tuple(f.gas, f.state) + rlp::encode(f.value) + rlp::encode(claim));
        } else {
            proofs = false;
            elided += encoded;
        }
        const auto zeros = std::count(f.data.begin(), f.data.begin() + literal, 0);
        info.intrinsic += 475 + 16 * f.data.size() - 12 * zeros;
        if (f.value && f.target != info.sender)
            info.intrinsic += 6000;
    }
    require(!batch, "unterminated batch");
    const auto regular = std::max(info.intrinsic + budget, t.floor);
    info.gas = regular + t.state;
    require(regular <= gas_cap && info.gas <= UINT32_MAX, "frame gas cap");

    preimage += list(elided);
    preimage += body;
    auto fees = sublist(body);
    require(rlp::decode_multi(fees, t.fee, t.priority) && fees.empty() && !(t.fee >> 128) &&
                !(t.priority >> 128) && body.size() <= 200 && rlp::decode(body, t.blobs) &&
                body.empty() && t.blobs.size() <= 6,
            "frame fees or blobs");
    for (const auto &hash : t.blobs)
        require(hash.bytes[0] == 1, "blob hash version");

    auto msg = bytes{6} + list(preimage);
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ctx{EVP_MD_CTX_new(), EVP_MD_CTX_free};
    if (!ctx || !EVP_DigestInit_ex(ctx.get(), EVP_shake256(), nullptr) ||
        !EVP_DigestUpdate(ctx.get(), msg.data(), msg.size()) ||
        !EVP_DigestFinalXOF(ctx.get(), t.hash.data(), t.hash.size()))
        throw Missing("SHAKE256 unavailable");
    std::copy_n(t.hash.begin(), 32, info.hash.bytes);
    for (auto &f : t.frames) {
        if (!f.claim)
            break;
        const size_t m = f.data[1];
        auto message = View{f.data}.substr(f.claim - m, m);
        if ((m == 32 || m == 40) && zero(message))
            std::copy_n(t.hash.begin(), m, f.data.begin() + f.claim - m);
    }
    const uint256 base = h ? h->base_fee : 0;
    const auto blob = h ? h->blob_base_fee.value_or(0) : uint256{};
    if (!t.blobs.empty() && blob > t.fee)
        throw FrameValidationError(INSUFFICIENT_MAX_FEE_PER_BLOB_GAS, "blob base fee above budget");
    t.blob_fee = blob * (GAS_PER_BLOB * t.blobs.size());
    const auto required = base * info.gas + t.blob_fee;
    if (t.fee < required)
        throw FrameValidationError(INSUFFICIENT_MAX_FEE_PER_GAS, "frame fee budget");
    const auto tip = std::min(t.fee - required, t.priority * info.gas);
    t.max_cost = required + tip;
    intx::be::unsafe::store(info.price, base + tip / info.gas);
    return t;
}

void check_secp(const Frame &f) {
    using namespace intx;
    constexpr auto half_order = 0x7fffffffffffffffffffffffffffffff5d576e7357a4501ddfe92f46681b20a0_u256;
    View sig = View{f.data}.substr(f.claim);
    require(f.gas >= 3100 && f.data[0] == 32 && f.data[1] == 32 && sig.size() == 65 && sig[0] <= 1 &&
                be::unsafe::load<uint256>(sig.data() + 33) <= half_order,
            "invalid secp256k1 proof");
    uint8_t pub[64];
    require(ecrecover_libsecp256k1(pub, std::span<const uint8_t, 32>{f.data.data() + 34, 32},
                                   std::span<const uint8_t, 64>{sig.data() + 1, 64}, sig[0]),
            "secp256k1 recovery failed");
    auto key = keccak256(pub);
    std::fill_n(key.bytes, 12, 0);
    require(std::equal(key.bytes, key.bytes + 32, f.data.begin() + 2), "wrong secp256k1 key");
}

bool check_protocol_proof(const Frame &f) {
    if (f.target == secp)
        check_secp(f);
    else if (f.target == sphincs)
        require(f.gas >= 23600 && f.data[0] == 40 && f.data[1] == 40 &&
                    frame_sphincs(View{f.data}.substr(2, 40), View{f.data}.substr(42, 40),
                                  View{f.data}.substr(f.claim)),
                "invalid leanSPHINCS proof");
    else
        return false;
    return true;
}

struct FrameReceipt {
    uint64_t status = 0;
    int64_t gas = 0, state = 0;
    std::vector<Log> logs{};
};
struct Approval {
    bool execution = false;
    std::optional<Address> payer;
};

class Execution final : public FrameContext {
    const FrameTx &tx;
    const BlockInfo &block;
    const OrbitHashes &hashes;
    State state;
    Vouches vouches;
    FrameTrace *trace;
    Transaction context{};
    Approval approval;
    std::vector<FrameReceipt> receipts;
    int64_t refund = 0;

    struct Snapshot {
        size_t journal;
        Vouches::Checkpoint vouches;
        Approval approval;
        int64_t refund;
    };
    Snapshot snapshot() const { return {state.checkpoint(), Vouches::checkpoint(), approval, refund}; }
    void rollback(const Snapshot &s) {
        Vouches::rollback(s.vouches);
        state.rollback(s.journal);
        approval = s.approval;
        refund = s.refund;
    }
    bool proves(const Address &address, View key) const {
        for (const auto &proof : tx.frames) {
            if (proof.mode != proof_mode)
                break;
            const size_t m = proof.data[1];
            if (proof.target == address && proof.data[0] == key.size() && (m == 32 || m == 40) &&
                View{proof.data}.substr(2, key.size()) == key &&
                std::equal(tx.hash.begin(), tx.hash.begin() + m, proof.data.begin() + 2 + key.size()))
                return true;
        }
        return false;
    }
    // Use evmone's storage handlers directly for the default account's reads
    // and writes. They share the access, gas, refund and rollback rules for
    // ordinary bytecode and use the same state-gas charge ownership journal.
    FrameReceipt default_code(const Frame &f, Host &host, bool keyed, int64_t access) {
        using namespace intx;
        constexpr auto key_slot =
            0x4cf110af0614b7abfdf5bfd60516d2af6541bc1d8bea938b4179b8d8c495c500_u256;
        auto &ctx = interpreter().context;
        evmc_message msg{};
        msg.recipient = to_evmc_address(f.target);
        msg.sender = to_evmc_address(context.sender);
        msg.state_gas = int64_t(f.state);
        msg.gas = int64_t(f.gas) - access;
        const auto space = ctx.enter_call_frame(msg);
        ExecutionState vm{space, msg, rev, host.get_interface(), host.to_context(), {}};
        int64_t gas = msg.gas;
        auto &left = vm.state_gas.left;
        auto fail = [&]() -> FrameReceipt {
            if (trace)
                trace->revert(receipts.size());
            return {.gas = int64_t(f.gas) - std::max(gas, int64_t{0})};
        };
        auto out = [&]() -> FrameReceipt { return {.gas = int64_t(f.gas)}; };
        auto success = [&]() -> FrameReceipt {
            refund += vm.gas_refund;
            return {.status = 1, .gas = int64_t(f.gas) - gas, .state = int64_t(f.state) - left};
        };

        const auto op = f.mode == verify ? 3 : f.data.front();
        if ((op == 3 && (!f.data.empty() || !(f.flags & approve_both))) ||
            (op == 2 && f.data.size() != 65) ||
            (op == 1 && (f.data.size() < 53 || f.data.size() > 85)) || (op == 0 && f.data.size() != 21))
            return fail();
        Address delegate;
        if (op == 0) {
            delegate = fixed<Address>(View{f.data}.substr(1));
            if (delegate == Address{} || delegate == default_account)
                return fail();
        }
        if (!keyed) {
            uint8_t key[32]{};
            std::copy_n(f.target.bytes, 20, key + 12);
            if (!proves(secp, {key, 32}))
                return fail();
        } else {
            uint8_t record[96]{};
            for (size_t i = 0; i < 2 || (i == 2 && record[20] > 43); ++i) {
                vm.stack_bottom[0] = key_slot + i;
                auto result = instr::core::sload(vm.stack_bottom + 1, gas - 100, vm);
                if (result.status != EVMC_SUCCESS || result.gas_left < 0)
                    return out();
                gas = result.gas_left;
                be::unsafe::store(record + 32 * i, vm.stack_bottom[0]);
                if (i == 1 && (record[20] < 32 || record[20] > 64))
                    return fail();
            }
            if (!proves(fixed<Address>({record, 20}), {record + 21, record[20]}))
                return fail();
        }
        if (op == 3) {
            const auto status = approve(f, unsigned(f.flags & approve_both), left);
            if (status == EVMC_SUCCESS)
                return success();
            return status == EVMC_REVERT ? fail() : out();
        }
        if (op == 2) {
            if (gas < 100)
                return out();
            gas -= 100;
            evmc::bytes32 key{};
            std::copy_n(f.data.data() + 1, 32, key.bytes);
            vouches.put(msg.recipient, key, !zero(View{f.data}.substr(33)));
            return success();
        }
        if (op == 1) {
            if (!proves(fixed<Address>(View{f.data}.substr(1, 20)), View{f.data}.substr(21)))
                return fail();
            delegate = default_account;
        }
        if (op == 0 || !keyed) {
            auto &sender = state.get(f.target);
            const auto cost = (sender.is_empty() ? NEW_ACCOUNT_STATE_GAS : 0) +
                              (keyed ? 0 : 23 * COST_PER_STATE_BYTE);
            if (left < cost || gas < 9000)
                return out();
            left -= cost;
            gas -= 9000;
            bytes code{0xef, 1, 1};
            code.append(delegate.bytes, 20);
            write_indicator(f.target, std::move(code));
        }
        if (op == 1) {
            uint8_t record[96]{};
            std::copy_n(f.data.begin() + 1, 20, record);
            record[20] = uint8_t(f.data.size() - 21);
            std::copy(f.data.begin() + 21, f.data.end(), record + 21);
            for (size_t i = 0; i < (record[20] > 43 ? 3 : 2); ++i) {
                vm.stack_bottom[0] = be::unsafe::load<uint256>(record + 32 * i);
                vm.stack_bottom[1] = key_slot + i;
                auto result = instr::core::sstore(vm.stack_bottom + 2, gas, vm);
                if (result.status != EVMC_SUCCESS)
                    return out();
                gas = result.gas_left;
            }
        }
        return success();
    }
    evmc_status_code approve(const Frame &f, unsigned scope, int64_t &left) {
        if (!scope || (scope & ~(f.flags & approve_both)))
            return EVMC_REVERT;
        auto next = approval;
        const auto sender = tx.info.sender;
        if (scope & approve_exec) {
            if (next.execution || f.target != sender)
                return EVMC_REVERT;
            next.execution = true;
        }
        if (scope & approve_pay) {
            if (next.payer || !next.execution || state.get(f.target).balance < tx.max_cost)
                return EVMC_REVERT;
            const auto &account = state.get(sender);
            const auto status = charge_frame_sender(account.nonce, account.is_empty(), left);
            if (status != EVMC_SUCCESS)
                return status;
            next.payer = f.target;
            auto &from = state.touch(sender);
            state.journal_bump_nonce(from);
            ++from.nonce;
            auto &payer = state.touch(f.target);
            state.journal_balance_change(payer);
            payer.balance -= tx.max_cost;
        }
        undo.push_back(approval);
        approval = next;
        return EVMC_SUCCESS;
    }

    using Slot = std::pair<evmc::address, evmc::bytes32>;
    struct Charge {
        Slot slot;
        size_t owner;
        bool add, earlier;
    };
    std::map<Slot, size_t> owners;
    struct Indicator {
        Address owner;
        bytes code;
        Hash hash;
        bool changed;
    };
    std::vector<std::variant<Approval, Charge, Indicator>> undo;
    void write_indicator(const Address &owner, bytes code) {
        auto &account = state.touch(owner);
        undo.emplace_back(Indicator{owner, account.code, account.code_hash, account.code_changed});
        account.code = std::move(code);
        account.code_hash = digest(account.code);
        account.code_changed = true;
        // A later frame can replace the indicator before the transaction
        // diff reaches World. Its bytes may already satisfy a witness read.
        state.remember_code(account.code_hash, account.code);
    }
    bool storage(const evmc::address &address, const evmc::bytes32 &key, bool add,
                 int64_t &left) noexcept override {
        Slot slot{address, key};
        const auto index = receipts.size();
        if (add) {
            if (left < STORAGE_SET_STATE_GAS)
                return false;
            left -= STORAGE_SET_STATE_GAS;
            owners[slot] = index;
            undo.emplace_back(Charge{slot, index, true, false});
        } else {
            const auto it = owners.find(slot);
            if (it == owners.end())
                return false;
            const auto owner = it->second;
            if (owner == index)
                left += STORAGE_SET_STATE_GAS;
            else
                receipts[owner].state -= STORAGE_SET_STATE_GAS;
            undo.emplace_back(Charge{slot, owner, false, owner != index});
            owners.erase(it);
        }
        return true;
    }
    size_t checkpoint() const noexcept override { return undo.size(); }
    void rollback(size_t n) noexcept override {
        while (undo.size() > n) {
            if (auto prior = std::get_if<Approval>(&undo.back()))
                approval = *prior;
            else if (auto prior = std::get_if<Indicator>(&undo.back())) {
                auto &sender = state.get(prior->owner);
                sender.code = std::move(prior->code);
                sender.code_hash = prior->hash;
                sender.code_changed = prior->changed;
            } else {
                auto &change = std::get<Charge>(undo.back());
                if (change.add)
                    owners.erase(change.slot);
                else {
                    owners[change.slot] = change.owner;
                    if (change.earlier)
                        receipts[change.owner].state += STORAGE_SET_STATE_GAS;
                }
            }
            undo.pop_back();
        }
    }
    bool pure_call(const uint256 &word) const noexcept override {
        auto target = precompile_target(hashes, intx::be::trunc<Address>(word));
        // EIP-8151 changed ECRECOVER to read account state.
        return target != 0x01_address && is_precompile(rev, target);
    }
    bool has_claim(const uint256 &address, View claim) const noexcept {
        if (address >> 160 || claim.size() != size_t(2 + claim[0] + claim[1]))
            return false;
        const auto target = intx::be::trunc<Address>(address);
        auto key = claim.substr(0, 2 + claim[0]);
        auto msg = claim.substr(key.size());
        if ((msg.size() == 32 || msg.size() == 40) && zero(msg))
            msg = View{tx.hash.data(), msg.size()};
        for (const auto &f : tx.frames) {
            if (f.mode != proof_mode)
                break;
            auto resolved = View{f.data}.substr(0, f.claim);
            if (f.target == target && resolved.starts_with(key) && resolved.substr(key.size()) == msg)
                return true;
        }
        return false;
    }
    static void copy_data(uint8_t *out, size_t n, View data, const uint256 &offset) noexcept {
        const auto pos = size_t(std::min(offset, uint256{data.size()}));
        const auto size = std::min(n, data.size() - pos);
        std::copy_n(data.data() + pos, size, out);
        std::fill(out + size, out + n, 0);
    }

    bool step(uint8_t op, uint256 *&end, int64_t &gas, ExecutionState &vm) noexcept override {
        const auto index = receipts.size();
        const auto &current = tx.frames[index];
        auto halt = [&](evmc_status_code status) {
            vm.status = status;
            return false;
        };
        const auto count = op == 0xaa || op == 0xb4 ? 3 : op == 0xb2 ? 4 : op == 0xb0 ? 1 : 2;
        if (end - vm.stack_bottom < count)
            return halt(EVMC_STACK_UNDERFLOW);
        gas -= (op == 0xaa ? 0 : op == 0xb0 || op == 0xb3 ? 2 : 3);
        if (gas < 0)
            return halt(EVMC_OUT_OF_GAS);
        auto pop = [&] { return *--end; };
        auto push = [&](uint256 value) {
            *end++ = value;
            return true;
        };
        auto region = [&](const uint256 &offset, const uint256 &size) {
            return check_memory(gas, vm.memory, offset, size) &&
                   (gas -= copy_cost(uint64_t(size))) >= 0;
        };
        const auto first = pop();
        if (op == 0xaa) {
            const auto size = pop(), scope = pop();
            if (!check_memory(gas, vm.memory, first, size))
                return halt(EVMC_OUT_OF_GAS);
            if (current.mode != verify && vm.in_static_mode())
                return halt(EVMC_STATIC_MODE_VIOLATION);
            if (to_address(vm.msg->recipient) != current.target || scope > approve_both)
                return halt(EVMC_REVERT);
            const auto status = approve(current, unsigned(scope), vm.state_gas.left);
            if (status != EVMC_SUCCESS)
                return halt(status);
            vm.output_offset = size ? size_t(first) : 0;
            vm.output_size = size_t(size);
            return halt(EVMC_SUCCESS);
        }
        if (op == 0xb0) {
            if (first > 11)
                return halt(EVMC_FAILURE);
            switch (unsigned(first)) {
            case 0:
                return push(6);
            case 1:
                return push(tx.info.nonce);
            case 2:
                return push(intx::be::load<uint256>(tx.info.sender));
            case 3:
                return push(tx.priority);
            case 4:
                return push(tx.fee);
            case 7:
                return push(tx.blobs.size());
            case 9:
                return push(tx.frames.size());
            case 10:
                return push(index);
            case 11:
                return push(uint64_t(vm.state_gas.left));
            default:
                return halt(EVMC_FAILURE);
            }
        }
        if (op == 0xb4) {
            const auto offset = pop(), size = pop();
            if (size < 66 || size > 130)
                return push(0);
            if (!region(offset, size))
                return halt(EVMC_OUT_OF_GAS);
            return push(has_claim(first, {&vm.memory[size_t(offset)], size_t(size)}));
        }
        if (op == 0xb3) {
            const auto param = pop();
            if (first >= tx.frames.size() || param > 11)
                return halt(EVMC_FAILURE);
            const auto i = size_t(first);
            const auto &f = tx.frames[i];
            if ((param == 5 || param >= 10) && i >= index)
                return halt(EVMC_FAILURE);
            switch (unsigned(param)) {
            case 0:
                return push(intx::be::load<uint256>(f.target));
            case 1:
                return push(f.gas);
            case 2:
                return push(f.mode);
            case 3:
                return push(f.flags);
            case 4:
                return push(f.data.size());
            case 5:
                return push(receipts[i].status);
            case 6:
                return push(f.flags & approve_both);
            case 7:
                return push((f.flags & atomic) != 0);
            case 8:
                return push(f.value);
            case 9:
                return push(f.state);
            case 10:
                return push(uint64_t(receipts[i].gas));
            case 11:
                return push(uint64_t(receipts[i].state));
            default:
                return halt(EVMC_FAILURE);
            }
        }
        const auto offset = op == 0xb1 ? first : pop();
        const auto size = op == 0xb1 ? uint256{32} : pop();
        const auto i = pop();
        if (i >= tx.frames.size() || tx.frames[size_t(i)].mode == proof_mode)
            return halt(EVMC_FAILURE);
        auto &data = tx.frames[size_t(i)].data;
        if (op == 0xb1) {
            uint8_t word[32];
            copy_data(word, 32, data, offset);
            return push(intx::be::load<uint256>(word));
        }
        if (!region(first, size))
            return halt(EVMC_OUT_OF_GAS);
        if (size)
            copy_data(&vm.memory[size_t(first)], size_t(size), data, offset);
        return true;
    }

    void contract_proof(const Frame &f) {
        require(f.gas >= 3000 && !is_precompile(rev, precompile_target(hashes, f.target)),
                "invalid proof target");
        auto code = state.get_code(f.target);
        require(!code.empty() &&
                    !(code.size() == 23 && code[0] == 0xef && code[1] == 1 && code[2] <= 1),
                "empty or delegated proof verifier");
        auto &[vm, ctx] = trace ? trace->engine : interpreter();
        context.sender = frame_entry_point;
        Host host{rev, vm, ctx, state, block, hashes, context};
        evmc_message msg{};
        msg.kind = EVMC_CALL;
        msg.sender = to_evmc_address(frame_entry_point);
        msg.recipient = msg.code_address = to_evmc_address(f.target);
        msg.gas = int64_t(f.gas) - 3000;
        msg.flags = EVMC_STATIC;
        msg.input_data = f.data.data();
        msg.input_size = f.data.size();
        const auto before = snapshot();
        if (trace && trace->enter)
            trace->enter(receipts.size(), false);
        pure = true;
        auto result = host.call(msg);
        pure = false;
        rollback(before);
        if (trace)
            trace->result(receipts.size(), result);
        require(result.status_code == EVMC_SUCCESS, "proof contract rejected claim");
    }

    FrameReceipt run(const Frame &f, bool pool) {
        FrameReceipt r{.gas = int64_t(f.gas)};
        if (f.mode == proof_mode) {
            if (!check_protocol_proof(f))
                contract_proof(f);
            r.status = 1;
            return r;
        }
        require(f.mode != sender_mode || approval.execution, "sender frame without authorization");
        auto &[vm, ctx] = trace ? trace->engine : interpreter();
        context.sender = f.mode == sender_mode ? tx.info.sender : frame_entry_point;
        Host host{rev, vm, ctx, state, block, hashes, context};
        const auto recipient = to_evmc_address(f.target);
        const auto access = host.access_account(recipient) == EVMC_ACCESS_WARM ? 100 : 3000;
        if (r.gas < access)
            return r;
        int64_t left = f.state;
        auto code = state.get_code(f.target);
        if (pool && f.mode == 0) {
            static const auto runtime = unhex(
                "7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe0"
                "3601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3");
            require(!tx.info.nonce && state.get_code(tx.info.sender).empty() && code == runtime,
                    "invalid pool factory or sender");
        }
        if (pool && f.mode == verify && f.explicit_target && f.target == expiry) {
            // This is the only prefix frame allowed to read TIMESTAMP.
            static const auto runtime = unhex("60083614600a575f5ffd5b5f3560c01c4211601657005b5f5ffd");
            require(code == runtime, "noncanonical expiry verifier");
        }
        const bool keyed = code.size() == 23 && code[0] == 0xef && code[1] == 1 && code[2] == 1 &&
                           code.substr(3) == View{default_account.bytes, 20};
        const bool native_verifier = verifier(f.target);
        const bool precompile =
            !native_verifier && is_precompile(rev, precompile_target(hashes, f.target));
        const bool reserved = native_verifier || precompile;
        const bool defaults = (code.empty() || keyed) && !reserved;
        if (f.value && state.get(context.sender).balance < f.value) {
            if (trace)
                trace->revert(receipts.size());
            return {.gas = access};
        }
        if (defaults && (f.mode == verify || (f.mode == sender_mode && f.target == tx.info.sender &&
                                              !f.data.empty() && f.data[0] <= 2)))
            return default_code(f, host, keyed, access);
        if (defaults && keyed) {
            // EIP-8141 does not read, charge or warm the reserved default address.
            if (f.value && context.sender != f.target) {
                auto &sender = state.get(context.sender);
                auto &target = state.get(f.target);
                state.journal_balance_change(sender);
                state.journal_balance_change(target);
                sender.balance -= f.value;
                target.balance += f.value;
                emit_transfer_log(r.logs, context.sender, f.target, f.value);
            }
            r.gas = access;
            r.status = 1;
            return r;
        }
        if (f.value && !host.account_exists(recipient)) {
            if (left < NEW_ACCOUNT_STATE_GAS)
                return r;
            left -= NEW_ACCOUNT_STATE_GAS;
        }
        evmc_message msg{};
        msg.kind = EVMC_CALL;
        msg.gas = r.gas - access;
        msg.state_gas = left;
        msg.recipient = msg.code_address = recipient;
        msg.sender = to_evmc_address(context.sender);
        msg.input_data = f.data.data();
        msg.input_size = f.data.size();
        msg.value = intx::be::store<evmc::uint256be>(f.value);
        if (f.mode == verify)
            msg.flags = EVMC_STATIC;
        if (!reserved && code.size() == 23 && code[0] == 0xef && code[1] == 1 && code[2] <= 1) {
            msg.flags |= EVMC_DELEGATED;
            std::copy_n(code.data() + 3, 20, msg.code_address.bytes);
            msg.gas -= host.access_account(msg.code_address) == EVMC_ACCESS_WARM ? 100 : 3000;
            if (msg.gas < 0)
                return r;
        }
        if (trace && trace->enter)
            trace->enter(receipts.size(), precompile);
        deploying = pool && f.mode == 0;
        validating = deploying || (pool && f.mode == verify && f.flags == approve_both);
        auto result = host.call(msg);
        validating = deploying = false;
        if (trace)
            trace->result(receipts.size(), result);
        if (result.state_gas.spilled || result.state_gas.left > left)
            throw Missing("inconsistent frame state gas");
        r.gas -= result.gas_left;
        if (result.status_code == EVMC_SUCCESS) {
            r.status = 1;
            r.state = int64_t(f.state) - result.state_gas.left;
            r.logs = host.take_logs();
            refund += result.gas_refund;
        }
        return r;
    }

  public:
    Execution(const StateView &world, const BlockInfo &h, const OrbitHashes &history, const FrameTx &t,
              FrameTrace *observer = nullptr)
        : tx{t}, block{h}, hashes{history}, state{world}, trace{observer} {
        vouches.frames = this;
        require(t.info.chain == h.chain_id, "frame chain id");
        context.max_gas_price = context.max_priority_gas_price = intx::be::load<uint256>(t.info.price);
        context.blob_hashes = t.blobs;
    }
    void execute(bool pool) {
        const auto count = pool ? tx.prefix() : tx.frames.size();
        receipts.reserve(count);
        // Public pool proof targets are protocol verifiers. Authenticate
        // them before any account lookups and retain their receipts.
        while (pool && receipts.size() < count && tx.frames[receipts.size()].mode == proof_mode)
            receipts.push_back(run(tx.frames[receipts.size()], true));
        auto &sender = state.get(tx.info.sender);
        if (sender.nonce != tx.info.nonce)
            throw FrameValidationError(tx.info.nonce < sender.nonce ? NONCE_TOO_LOW : NONCE_TOO_HIGH,
                                       "frame nonce");
        if (pool)
            require(sender.balance >= tx.fee, "insufficient frame sender balance");
        sender.access_status = EVMC_ACCESS_WARM;
        state.access(block.coinbase).access_status = EVMC_ACCESS_WARM;
        bool skip = false;
        size_t first = 0;
        std::optional<Snapshot> batch;
        for (size_t i = receipts.size(); i < count; ++i) {
            const auto &f = tx.frames[i];
            const auto more = f.flags & atomic;
            if (skip) {
                receipts.push_back({.status = 2});
                skip = more;
                continue;
            }
            for (auto *slot : transient)
                std::fill_n(slot, 32, 0);
            transient.clear();
            auto before = snapshot();
            if (trace && !batch)
                trace->logs(false);
            if (more && !batch) {
                first = i;
                batch = before;
            }
            auto &result = receipts.emplace_back(run(f, pool));
            require(!pool || result.status, "failed pool prefix frame");
            if (result.status) {
                vouches.commit_frame([&](auto &owner, bytes code) {
                    write_indicator(to_address(owner), std::move(code));
                });
            } else {
                require(f.mode != verify, "verification frame failed");
                rollback(batch.value_or(before));
                if (trace)
                    trace->logs(true);
                if (batch) {
                    for (size_t j = first; j < i; ++j) {
                        receipts[j].logs.clear();
                        receipts[j].state = 0;
                    }
                    skip = more;
                    batch.reset();
                }
            }
            if (!more)
                batch.reset();
        }
        require(approval.payer.has_value(), "no approved frame payer");
    }
    FrameTransition settle(int64_t cumulative) {
        FrameTransition result{};
        auto &r = result.receipt;
        int64_t gas = tx.info.intrinsic;
        bytes encoded;
        r.status = EVMC_SUCCESS;
        for (size_t i = 0; i < receipts.size(); ++i) {
            const auto &f = receipts[i];
            if (trace && trace->settle) {
                const auto &call = tx.frames[i];
                trace->settle(i,
                              {call.mode == sender_mode ? tx.info.sender : frame_entry_point,
                               call.target, call.mode == verify || call.mode == proof_mode, call.data,
                               call.value, call.gas, call.state, f.gas, f.state, f.status});
            }
            gas += f.gas;
            r.state_gas_used += f.state;
            if (f.status != 1)
                r.status = EVMC_FAILURE;
            r.logs.insert(r.logs.end(), f.logs.begin(), f.logs.end());
            encoded +=
                list(rlp::encode(f.status) + rlp::encode_tuple(f.gas, f.state) + rlp::encode(f.logs));
        }
        const int64_t floor = tx.floor;
        const auto paid = gas - std::min(refund, (gas + r.state_gas_used) / 5);
        r.gas_used = std::max(paid, floor) + r.state_gas_used;
        r.block_gas_used = std::max(gas, floor) + r.state_gas_used;
        r.cumulative_gas_used = cumulative + r.gas_used;
        r.logs_bloom_filter = compute_bloom_filter(r.logs);
        const auto payer = *approval.payer;
        const auto remainder =
            tx.max_cost - uint256{block.base_fee} * uint64_t(r.gas_used) - tx.blob_fee;
        result.tip = std::min(remainder, tx.priority * uint64_t(r.gas_used));
        state.touch(payer).balance += remainder - result.tip;
        state.touch(block.coinbase).balance += result.tip;
        r.state_diff = state.build_diff(rev);
        vouches.apply(r.state_diff);
        result.encoded =
            bytes{6} + list(rlp::encode(r.cumulative_gas_used) + rlp::encode(payer) + list(encoded));
        return result;
    }
};
} // namespace

std::vector<Hash> check_frame_peer_payload(View raw, uint64_t chain) {
    // Recheck the state-independent rules even when the local head or pool
    // policy rejected the frame before reaching proof verification.
    auto tx = decode_frame(raw, nullptr);
    require(tx.info.chain == chain, "frame chain id");
    for (const auto &f : tx.frames) {
        if (f.mode != proof_mode)
            break;
        // Contract verifiers depend on state and are excluded by pool policy.
        check_protocol_proof(f);
    }
    return std::move(tx.blobs);
}

#ifndef ETHCPP_BOGOTA
FrameInfo frame_info(View raw, const Header *h, bool admission) {
    auto tx = decode_frame(raw, h);
    if (admission)
        tx.prefix();
    return tx.info;
}
#endif
TransactionReceipt bogota_transition(const StateView &state, const Header &h, History &history,
                                     const Transaction &tx, Interpreter &engine,
                                     TransactionProperties props, bool lift_cap) {
    // Ordinary calls and call traces can spend all gas on execution. Gas
    // estimates and historical traces retain the two transaction gas limits.
    if (lift_cap) {
        props.execution_gas_limit += props.state_gas_limit;
        props.state_gas_limit = 0;
    }
    Vouches vouches;
    auto result =
        transition(state, h, OrbitHashes{history}, tx, h.rev, engine.vm, engine.context, props);
    vouches.apply(result.state_diff);
    return result;
}
FrameTransition execute_frame(const StateView &world, const BlockInfo &h, const OrbitHashes &history,
                              View raw, int64_t regular, int64_t state_left, int64_t blobs,
                              int64_t cumulative, FrameTrace *trace) {
    auto tx = decode_frame(raw, &h);
    require(int64_t(tx.info.gas - tx.state) <= regular && int64_t(tx.state) <= state_left &&
                int64_t(tx.blobs.size() * GAS_PER_BLOB) <= blobs,
            "frame block gas capacity");
    Execution execution{world, h, history, tx, trace};
    execution.execute(false);
    return execution.settle(cumulative);
}
bool frame_fits_pool_gas(View raw, uint64_t limit) {
    return decode_frame(raw, nullptr).fits(limit);
}
#ifndef ETHCPP_BOGOTA
void validate_frame(Store &store, History &history, const Header &h, const BlobParams &,
                    const bytes &raw) {
    validate_native_prefix(store, history, h, raw, false);
}
#endif
void validate_native_prefix(Store &store, History &history, const Header &h, View raw,
                            bool deploy_only) {
    auto tx = decode_frame(raw, &h);
    if (deploy_only) {
        const auto count = tx.prefix();
        require(count >= 2 && tx.frames[count - 2].mode == 0, "expected deploy frame");
    }
    require(tx.fits(uint64_t(h.gas_limit)), "frame pool gas limit");
    World world{store, h.state_root};
    OrbitHashes hashes{history};
    Execution execution{world, h, hashes, tx};
    try {
        execution.execute(true);
    } catch (const Invalid &) {
        // A failed state read can look like a missing approval or stale nonce.
        world.check();
        history.check();
        throw;
    }
    world.check();
    history.check();
}
} // namespace eth
