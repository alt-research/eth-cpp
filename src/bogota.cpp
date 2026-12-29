#include "bogota.hpp"
#include "node.hpp"
#include <test/state/state_diff.hpp>

namespace eth {
namespace {
// All input slices are borrowed for one call. A failed storage read, panic, or
// adapter protocol error is a local failure, never an invalid-block verdict.
enum class Mode : uint8_t { Block, StateTest, Pool, Call, Estimate };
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
    bool revert = false;
    std::optional<Hash> expected_code;
    uint64_t gas = 0;
    BloomFilter bloom{};
    Hash logs = EmptyListHash;
    Context(Store &s, BlockHashes &h, const Hash &r) : store(s), history(h), root(r), world(s, r) {}

    bytes read(uint32_t kind, View key) {
        switch (kind) {
        case 0:
            return lookup(store, root, path_of(fixed<Address>(key)));
        case 1: {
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
        default:
            throw Missing("unknown LEVM output");
        case 12:
        case 13:
            output = bytes{data};
            revert = kind == 13;
            break;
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
} // namespace

static_assert(offsetof(FrameInfo, price) == 52 && offsetof(FrameInfo, chain) == 88 &&
              sizeof(FrameInfo) == 120);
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
std::optional<bytes> simulate_bogota(Store &store, History &history, const Header &h,
                                     const BlobParams &bp, const Json &call, bool estimate,
                                     bool mandatory) {
    Block b;
    b.h = h;
    Context ctx(store, history, h.state_root);
    try {
        ctx.run(b, bp, estimate ? Mode::Estimate : Mode::Call, call.dump());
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
            throw RpcError(3, "execution reverted", hex_data(*ctx.output));
        return {};
    }
    return std::move(ctx.output);
}
void validate_frame(Store &store, History &history, const Header &h, const BlobParams &bp,
                    const bytes &raw) {
    auto info = frame_info(raw, &h, true);
    require(info.chain == h.chain_id && info.gas <= uint64_t(h.gas_limit), "frame chain or gas limit");
    // Run prefix execution on a disposable view. The caller separately
    // checks the blob wrapper against the signed versioned hashes.
    Context ctx(store, history, h.state_root);
    Block b;
    b.h = h;
    b.txs.push_back(raw);
    ctx.run(b, bp, Mode::Pool);
    history.check();
}
Result execute_bogota(Store &s, History &history, const Header &parent, Block &b, const Chain &c,
                      unsigned jobs, bool build) {
    auto &h = b.h;
    auto bp = c.at(h.timestamp).blob;
    Context ctx(s, history, parent.state_root);
    auto transactions = ordered_root(b.txs), withdrawals = withdrawal_root(h.withdrawals);
    if (!build) {
        require(h.tx_root == transactions, "transactions root");
        require(h.withdrawal_root == withdrawals, "withdrawals root");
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
    auto root = ctx.world.commit(jobs);
    auto receipts = ordered_root(result.receipts);
    auto requests = calculate_requests_hash(result.requests);
    auto bal = digest(result.bal);
    if (build) {
        h.tx_root = transactions;
        h.withdrawal_root = withdrawals;
        h.state_root = root;
        h.receipt_root = receipts;
        h.bloom = ctx.bloom;
        h.blob_gas_used = blob_gas;
        h.gas_used = ctx.gas;
        h.requests = requests;
        h.bal = bal;
        h.hash = digest(h.encode());
        validate_header(h, parent, c);
        require(b.encode().size() <= 8388608, "block too large");
    } else {
        require(ctx.gas == uint64_t(h.gas_used), "gas used mismatch");
        require(blob_gas == h.blob_gas_used, "blob gas mismatch");
        require(View(ctx.bloom) == View(h.bloom), "logs bloom mismatch");
        require(receipts == h.receipt_root, "receipts root");
        require(requests == h.requests, "requests");
        require(bal == h.bal, "block access list");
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
