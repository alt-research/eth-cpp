#include "bogota.hpp"
#include "block_size.hpp"
#include "dao.hpp"
#include "frame.hpp"
#include "history.hpp"
#include "interpreter.hpp"
#include "orbit_evm.hpp"
#include "pool_rpc.hpp"
#include "stateless.hpp"
#include <atomic>
#include <future>
#include <evmone/constants.hpp>
#include <evmone/delegation.hpp>
#include <test/state/host.hpp>
#include <test/state/precompiles_libsecp256k1.hpp>
#include <test/state/system_contracts.hpp>
#include <test/state/bal.hpp>
namespace eth {
namespace {
// EIP-155 and EIP-2718. Keep the signed fields in their original canonical RLP.
Address sender(const Transaction &tx, View raw, Revision rev, bytes *public_key = nullptr) {
    using namespace intx;
    constexpr auto half_order = 0x7fffffffffffffffffffffffffffffff5d576e7357a4501ddfe92f46681b20a0_u256;
    require(rev == Revision::FRONTIER || tx.s <= half_order, "high s");
    require(rev >= Revision::SPURIOUS_DRAGON || !tx.chain_id_protected(),
            "premature EIP-155 transaction");
    bool typed = tx.type != Transaction::Type::legacy;
    auto body = single_list(raw.substr(typed));
    auto fields = body;
    for (unsigned i = 0;
         i < ((typed ? std::array<unsigned, 5>{0, 8, 9, 11, 10}[unsigned(tx.type)] : 6)); ++i)
        take(fields);
    // The unsigned prefix can contain the entire calldata and access list.
    // Size the RLP list without the signature, then copy those bytes once.
    const auto payload = body.substr(0, body.size() - fields.size());
    bytes suffix;
    if (!typed && tx.chain_id_protected()) {
        suffix = rlp::encode(tx.chain_id);
        suffix += uint8_t(0x80);
        suffix += uint8_t(0x80);
    }
    const auto size = payload.size() + suffix.size();
    const auto prefix = rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(size);
    bytes signed_bytes;
    signed_bytes.reserve(typed + prefix.size() + size);
    if (typed)
        signed_bytes += raw.front();
    signed_bytes += prefix;
    signed_bytes += payload;
    signed_bytes += suffix;
    auto hash = digest(signed_bytes);
    uint8_t sig[64], pub[64];
    intx::be::unsafe::store(sig, tx.r);
    intx::be::unsafe::store(sig + 32, tx.s);
    require(ecrecover_libsecp256k1(pub, hash.bytes, sig, typed ? tx.v == 1 : tx.v % 2 == 0),
            "bad transaction signature");
    if (public_key)
        public_key->assign(pub, sizeof(pub));
    auto key_hash = keccak256(pub);
    return fixed<Address>({key_hash.bytes + 12, 20});
}
} // namespace
// EIP-7851 and EIP-8565 give each system call an independent transaction
// lifetime. Store its writes immediately, including deferred delegations, but
// keep the phase's common BAL index. No warmth or vouches cross the boundary.
StateDiff bogota_system(World &world, const Header &h, const OrbitHashes &hashes, Address addr,
                        View input, std::vector<Requests> *out) {
    auto &[vm, ctx] = interpreter();
    State state{world};
    Vouches vouches;
    Transaction tx{};
    tx.sender = SYSTEM_ADDRESS;
    tx.max_gas_price = h.base_fee;
    Host host{h.rev, vm, ctx, state, h, hashes, tx};
    const auto code = state.get_code(addr);
    world.check();
    if (out)
        require(!code.empty(), "missing Bogota request contract");
    evmc_message msg{};
    msg.kind = EVMC_CALL;
    msg.gas = 30'000'000;
    msg.state_gas = 16 * STORAGE_SET_STATE_GAS;
    msg.recipient = msg.code_address = to_evmc_address(addr);
    msg.sender = to_evmc_address(SYSTEM_ADDRESS);
    msg.input_data = input.data();
    msg.input_size = input.size();
    host.access_account(msg.sender);
    host.access_account(msg.recipient);
    host.access_account(to_evmc_address(h.coinbase));
    if (auto delegate = get_delegate_address(host, msg.recipient)) {
        msg.flags = EVMC_DELEGATED;
        msg.code_address = *delegate;
        msg.gas -= host.access_account(*delegate) == EVMC_ACCESS_WARM ? 100 : 3000;
    }
    auto result = host.call(msg);
    world.check();
    if (out) {
        require(result.status_code == EVMC_SUCCESS, "Bogota request contract failed");
        out->emplace_back(static_cast<Requests::Type>(out->size()),
                          View{result.output_data, result.output_size});
    }
    auto diff = state.build_diff(h.rev);
    vouches.apply(diff);
    return diff;
}
std::array<Address, 6> bogota_requests(const Chain &c) {
    const auto validator = c.legacy_queues ? 0x0000a087e18201adfab5f03b33cb571f7e158344_address
                                           : 0x8874c93c00294137fc7f76089058d1cdf40a8483_address;
    const auto builder = c.legacy_queues ? 0x00001d225e8c1148b8f9c412a514727f9808ee20_address
                                         : 0xb02e5e352e1abbd14ebb6968110cac90270b8483_address;
    return {WITHDRAWAL_REQUEST_ADDRESS, CONSOLIDATION_REQUEST_ADDRESS,
            BUILDER_DEPOSIT_CONTRACT_ADDRESS, BUILDER_EXIT_CONTRACT_ADDRESS, validator, builder};
}
namespace {
// Like Ethrex's direct receipt encoder, reserve the complete envelope once.
// Frame receipts have a different list layout and are encoded by execute_frame.
bytes encode_execution_receipt(const TransactionReceipt &r) {
    const auto list_prefix = [](size_t n) {
        return rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(n);
    };
    const auto data_prefix = [](View value) {
        if (value.size() == 1 && value.front() < rlp::SHORT_STRING_BASE)
            return bytes{};
        return rlp::internal::encode_length<rlp::SHORT_STRING_BASE>(value.size());
    };
    const auto log_size = [&](const Log &log) {
        // Address and topic fields have fixed-width one-byte RLP prefixes.
        const auto topics = 33 * log.topics.size();
        return 21 + list_prefix(topics).size() + topics + data_prefix(log.data).size() +
               log.data.size();
    };
    size_t logs = 0;
    for (const auto &log : r.logs) {
        const auto size = log_size(log);
        logs += list_prefix(size).size() + size;
    }
    const bool typed = r.type != Transaction::Type::legacy;
    require(!typed || !r.post_state, "typed receipt with pre-Byzantium state root");
    const auto gas = rlp::encode(uint64_t(r.cumulative_gas_used));
    const View bloom = r.logs_bloom_filter;
    const auto bloom_prefix = data_prefix(bloom);
    const auto logs_prefix = list_prefix(logs);
    const auto size = (r.post_state ? 33 : 1) + gas.size() + bloom_prefix.size() + bloom.size() +
                      logs_prefix.size() + logs;
    const auto header = list_prefix(size);
    bytes out;
    out.reserve(typed + header.size() + size);
    const auto fixed_field = [&](const auto &x) {
        out += uint8_t(rlp::SHORT_STRING_BASE + sizeof(x.bytes));
        out.append(x.bytes, sizeof(x.bytes));
    };
    if (typed)
        out += uint8_t(r.type);
    out += header;
    if (r.post_state)
        fixed_field(*r.post_state);
    else
        out += uint8_t(r.status == EVMC_SUCCESS ? 1 : 0x80);
    out += gas;
    out += bloom_prefix;
    out += bloom;
    out += logs_prefix;
    for (const auto &log : r.logs) {
        out += list_prefix(log_size(log));
        fixed_field(log.addr);
        out += list_prefix(33 * log.topics.size());
        for (const auto &topic : log.topics)
            fixed_field(topic);
        out += data_prefix(log.data);
        out += log.data;
    }
    return out;
}
void verify_hash(const Hash &actual, const Hash &expected, const char *name) {
    if (actual != expected)
        throw Invalid(std::string(name) + " computed " + hex_data(actual) + " expected " +
                      hex_data(expected));
}
} // namespace
// Standalone transaction fixtures assume mainnet's chain ID. Supply the
// signed nonce and an unlimited balance to isolate state-independent checks.
struct Funded final : StateView {
    uint64_t nonce = 0;
    std::optional<Account> get_account(const Address &) const noexcept override {
        return Account{nonce, ~uint256{}, evmone::state::Account::EMPTY_CODE_HASH, false};
    }
    bytes get_account_code(const Address &) const noexcept override { return {}; }
    Bytes32 get_storage(const Address &, const Bytes32 &) const noexcept override { return {}; }
};
int64_t inspect_envelope(View raw, Revision rev, const BlobParams &blob, Address &from) {
    auto tx = decode_transaction(raw);
    if (!tx && rev < Revision::OSAKA && !raw.empty()) {
        // Wire gas limits are unsigned. Historical transaction validity does
        // not impose a block limit. Keep the signed bytes for recovery and
        // use the largest EVMC gas budget solely to measure intrinsic gas.
        const auto type = raw.front() >= 0xc0 ? 0 : raw.front();
        require(type <= 4 && (type || raw.front() >= 0xc0), "invalid envelope");
        auto fields = single_list(raw.substr(type != 0));
        auto suffix = fields;
        for (int i = 0; i < (type == 0 ? 2 : type == 1 ? 3 : 4); ++i)
            take(suffix);
        bytes body{fields.substr(0, fields.size() - suffix.size())};
        uint64_t limit = 0;
        require(rlp::decode(suffix, limit) && limit > INT64_MAX, "invalid transaction encoding");
        body += rlp::encode(uint64_t(INT64_MAX));
        body.append(suffix);
        auto bounded = list(body);
        if (type)
            bounded.insert(bounded.begin(), uint8_t(type));
        tx = decode_transaction(bounded);
        if (tx) {
            auto max_cost = intx::uint512{limit} * tx->max_gas_price +
                            intx::uint512{tx->blob_gas_used()} * tx->max_blob_gas_price;
            require(max_cost <= intx::uint512{~uint256{}}, "gas cost overflow");
        }
    }
    require(tx.has_value(), "invalid transaction encoding");
    from = tx->sender = sender(*tx, raw, rev);
    // The value was decoded and signed, but solvency is not an envelope
    // constraint. Before EIP-2780 it has no effect on intrinsic gas.
    if (rev < Revision::AMSTERDAM)
        tx->value = 0;
    Funded funded;
    funded.nonce = tx->nonce;
    BlockInfo h;
    h.chain_id = 1;
    h.blob_base_fee = 0;
    h.gas_limit = INT64_MAX;
    auto check = validate_transaction(funded, h, *tx, rev, h.gas_limit, h.gas_limit,
                                      max_blob_gas_per_block(blob));
    if (auto error = std::get_if<std::error_code>(&check))
        throw Invalid(error->message());
    auto &gas = std::get<TransactionProperties>(check);
    return tx->gas_limit - gas.execution_gas_limit - gas.state_gas_limit;
}
// Besu's pending RPC returns the same uncompressed 64 bytes used by the
// normal sender check. Recover only selected rows and never retain the key.
bytes pending_public_key(const Transaction &tx, View raw) {
    bytes key;
    require(sender(tx, raw, Revision::PARIS, &key) == tx.sender, "inconsistent pooled sender");
    return key;
}

static Transaction decode_envelope(View raw) {
    auto tx = decode_transaction(raw);
    require(tx.has_value(), "invalid transaction encoding");
    return std::move(*tx);
}
Transaction signed_transaction(View raw, Revision rev) {
    auto tx = decode_envelope(raw);
    tx.sender = sender(tx, raw, rev);
    return tx;
}
HistorySenders::HistorySenders(const Block &b) : revision(b.h.rev) {
    entries.reserve(b.txs.size());
    for (const auto &raw : b.txs)
        entries.push_back({raw, signed_transaction(raw, revision).sender});
}
Address HistorySenders::recover(size_t index, View raw, Revision rev) const {
    if (revision == rev && index < entries.size() && entries[index].envelope == raw)
        return entries[index].sender;
    return signed_transaction(raw, rev).sender;
}
enum class Execution { Import, Build, Pool };
static Result execute_block(Store &store, History &history, const Header &parent, Block &block,
                            const Chain &c, unsigned jobs, Execution mode, StatelessRoots *computed,
                            const EnginePayload *decoded = nullptr,
                            const HistorySenders *prepared = nullptr,
                            std::unordered_set<Address> *changed = nullptr) {
    const bool build = mode != Execution::Import;
    if (computed)
        require(!build && store.witness_only && !store.base && !store.load && !history.parent_of,
                "stateless execution requires isolated inputs");
    auto &h = block.h;
    if (!build)
        validate_header(h, parent, c);
    auto bp = c.at(h.timestamp).blob;
    h.parent_timestamp = parent.timestamp;
    history.hashes[parent.number] = parent.hash;
    const bool amsterdam = h.rev >= Revision::AMSTERDAM;
    if (h.rev >= Revision::CANCUN)
        h.blob_base_fee = compute_blob_gas_price(bp, *h.excess_blob_gas);
#ifdef ETHCPP_BOGOTA
    if (c.at(h.timestamp).bogota && !c.legacy_queues)
        return execute_bogota(store, history, parent, block, c, jobs, build, computed, decoded,
                              changed);
#endif
    // As in Ethrex's early sender recovery, prioritize the canonical prefix.
    // Each worker owns a disjoint slice. The caller alone mutates EVM state.
    std::vector<Transaction> txs(block.txs.size());
    auto decode = [&](size_t i) {
        const auto &raw = block.txs[i];
#ifndef ETHCPP_BOGOTA
        if (!raw.empty() && raw.front() == 6 && c.at(h.timestamp).bogota && !c.legacy_queues) {
            // The sender is in the envelope and authorizes execution in a frame.
            // Read only the fields needed by the block-level precheck. The
            // full envelope, fee budget and signature hash are validated once
            // during execution against the current state.
            auto fields = single_list(View{raw}.substr(1));
            for (unsigned j = 0; j < 3; ++j)
                take(fields);
            require(rlp::decode(fields, txs[i].sender), "frame sender");
            take(fields);
            take(fields);
            require(fields.size() <= 200 && rlp::decode(fields, txs[i].blob_hashes) && fields.empty(),
                    "frame blob hashes");
            return;
        }
#endif
        txs[i] = decode_envelope(raw);
    };
    auto blobs_match = [&] {
        const auto &expected = *block.expected_blobs;
        size_t index = 0;
        for (const auto &tx : txs)
            for (const auto &hash : tx.blob_hashes)
                if (index == expected.size() || expected[index++] != hash)
                    return false;
        return index == expected.size();
    };
    constexpr size_t stride = 8;
    const bool large = !build && jobs >= 3 && txs.size() >= 48;
    // Check Engine's ordered side input before any state access, using the
    // same decoded envelopes that will execute. Only sender recovery overlaps.
    const bool predecoded = large && block.expected_blobs && EnginePayload::owns(decoded, block);
    if (predecoded)
        for (size_t i = 0; i < txs.size(); ++i)
            decode(i);
    // On mismatch, finish recovery before reporting the side-input error as
    // usual. A bad signature is intrinsic to the block, unlike a bad blob list.
    const bool overlap = large && (!block.expected_blobs || (predecoded && blobs_match()));
    auto recover = [&](size_t i) {
        if (!predecoded)
            decode(i);
        const auto &raw = block.txs[i];
        if (raw.front() != 6)
            txs[i].sender = prepared ? prepared->recover(i, raw, h.rev) : sender(txs[i], raw, h.rev);
    };
    const auto groups = overlap ? (txs.size() + stride - 1) / stride : 0;
    std::vector<std::promise<void>> ready(groups);
    std::atomic<size_t> next{0};
    // Join before destroying the promises and transaction buffers on any exit.
    std::deque<Worker> recoverers;
    for (size_t w = 0; w < std::min<size_t>(groups, jobs - 1); ++w) {
        recoverers.emplace_back([&] {
            for (;;) {
                auto group = next.fetch_add(1, std::memory_order_relaxed);
                if (group >= groups)
                    return;
                try {
                    auto end = std::min(txs.size(), (group + 1) * stride);
                    for (auto i = group * stride; i < end; ++i)
                        recover(i);
                    ready[group].set_value();
                } catch (...) {
                    ready[group].set_exception(std::current_exception());
                }
            }
        });
    }
    if (!build && !EnginePayload::owns(decoded, block)) {
        verify_hash(ordered_root(block.txs), h.tx_root, "transactions root");
        if (h.rev >= Revision::SHANGHAI)
            verify_hash(withdrawal_root(h.withdrawals), h.withdrawal_root, "withdrawals root");
    }
    if (!overlap)
        parallel_for(txs.size(), prepared || txs.size() < 12 ? 1 : jobs, recover);
    if (block.expected_blobs && !overlap)
        require(blobs_match(), "blob versioned hashes");
    auto &[vm, context] = interpreter();
    const bool bogota = c.at(h.timestamp).bogota;
    const OrbitHashes orbit{history};
    const BlockHashes &hashes = bogota ? static_cast<const BlockHashes &>(orbit) : history;
    World world(store, parent.state_root), initial(store, parent.state_root);
    if (c.dao_block && uint64_t(h.number) == *c.dao_block)
        apply_dao(world);
    BalBuilder builder;
    auto apply = [&](size_t index, const StateDiff &diff) {
        history.check();
        world.check();
        if (amsterdam) {
            builder.record_diff(static_cast<uint32_t>(index), diff, initial);
            initial.check();
        }
        world.apply(diff);
    };
    // Before EIP-4399 opcode 0x44 reads difficulty. Preserve the original mix digest
    // in the header for hashing and use a separate context only on those forks.
    std::optional<BlockInfo> historical;
    if (h.rev < Revision::PARIS) {
        historical = h;
        historical->prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    }
    const BlockInfo &env = historical ? *historical : static_cast<const BlockInfo &>(h);
    if (bogota) {
        apply(0, bogota_system(world, h, orbit, BEACON_ROOTS_ADDRESS, View{h.parent_beacon_block_root.bytes, 32},
                               nullptr));
        apply(0, bogota_system(world, h, orbit, HISTORY_STORAGE_ADDRESS, View{parent.hash.bytes, 32}, nullptr));
    } else
        apply(0, system_call_block_start(world, h, history, h.rev, vm, context));
    int64_t regular = h.gas_limit, state_left = h.gas_limit, cumulative = 0;
    int64_t blobs = max_blob_gas_per_block(bp);
    std::vector<TransactionReceipt> receipts;
    receipts.reserve(txs.size());
    Result out;
    std::vector<bytes> selected;
    std::optional<ProposalSize> budget;
    if (mode == Execution::Pool && h.rev >= Revision::OSAKA && !txs.empty())
        budget.emplace(h);
    out.receipts.reserve(txs.size());
    for (size_t i = 0; i < txs.size(); ++i) {
        if (overlap && i % stride == 0)
            ready[i / stride].get_future().get();
        auto &tx = txs[i];
        // Only a transaction accepted into the proposal consumes space.
        // Keep scanning after a skipped transaction for independent senders.
        auto projected = budget;
        if (projected && !projected->append(block.txs[i], tx.blob_hashes.size()))
            continue;
#ifndef ETHCPP_BOGOTA
        if (block.txs[i].front() == 6) {
            FrameTransition frame;
            try {
                frame = execute_frame(world, env, orbit, block.txs[i], regular, state_left, blobs, cumulative);
            } catch (const Invalid &) {
                world.check();
                history.check();
                if (build)
                    continue;
                throw;
            }
            auto &r = frame.receipt;
            apply(receipts.size() + 1, r.state_diff);
            if (build) {
                budget = projected;
                selected.push_back(std::move(block.txs[i]));
                out.value += frame.tip;
            }
            regular -= r.block_gas_used - r.state_gas_used;
            state_left -= r.state_gas_used;
            blobs -= static_cast<int64_t>(tx.blob_gas_used());
            cumulative = r.cumulative_gas_used;
            r.state_diff = {};
            out.receipts.push_back(std::move(frame.encoded));
            receipts.push_back(std::move(r));
            continue;
        }
#endif
        auto valid = validate_transaction(world, h, tx, h.rev, regular, state_left, blobs);
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid)) {
            if (build)
                continue;
            throw Invalid("tx " + std::to_string(i) + " " + err->message());
        }
        std::optional<Vouches> vouches;
        if (bogota)
            vouches.emplace();
        auto r = transition(world, env, hashes, tx, h.rev, vm, context,
                            std::get<TransactionProperties>(valid));
        if (vouches)
            vouches->apply(r.state_diff);
        apply(receipts.size() + 1, r.state_diff);
        if (build) {
            budget = projected;
            selected.push_back(std::move(block.txs[i]));
            out.value += uint256{uint64_t(r.gas_used)} *
                         std::min(tx.max_priority_gas_price, tx.max_gas_price - h.base_fee);
        }
        r.output = {};
        r.state_diff = {};
        regular -= r.block_gas_used - r.state_gas_used;
        state_left -= r.state_gas_used;
        blobs -= static_cast<int64_t>(tx.blob_gas_used());
        cumulative += r.gas_used;
        r.cumulative_gas_used = cumulative;
        if (h.rev < Revision::BYZANTIUM) {
            if (changed)
                world.collect_changed(*changed);
            r.post_state = world.checkpoint();
        }
        out.receipts.push_back(encode_execution_receipt(r));
        receipts.push_back(std::move(r));
    }
    out.regular_gas_used = uint64_t(h.gas_limit - regular);
    out.state_gas_used = uint64_t(h.gas_limit - state_left);
    recoverers.clear();
    if (build) {
        block.txs = std::move(selected);
        h.tx_root = ordered_root(block.txs);
        h.withdrawal_root = withdrawal_root(h.withdrawals);
    }
    // The encoded receipts are immutable from here. Hash them alongside
    // finalization, request processing and the state trie, within the job limit.
    std::future<Hash> receipt_task;
    if (jobs >= 3 && out.receipts.size() >= 64) {
        receipt_task = std::async(std::launch::async, [&] { return ordered_root(out.receipts); });
        --jobs;
    }
    const auto end = receipts.size() + 1;
    std::optional<uint64_t> reward;
    if (h.rev < Revision::PARIS)
        reward = (h.rev < Revision::BYZANTIUM    ? 5
                  : h.rev < Revision::PETERSBURG ? 3
                                                 : 2) *
                 1000000000000000000ULL;
    apply(end, finalize(world, h.rev, h.coinbase, reward, h.ommers, h.withdrawals));
    if (h.rev >= Revision::PRAGUE) {
        // Filter by emitter without mutating the logs used to compute the bloom.
        auto deposits = collect_deposit_requests(c.contracts, receipts);
        require(deposits.has_value(), "malformed deposit");
        out.requests.push_back(std::move(*deposits));
        if (bogota) {
            for (const auto &address : bogota_requests(c))
                apply(end, bogota_system(world, h, orbit, address, {}, &out.requests));
        } else {
            auto result = system_call_block_end(c.contracts, world, h, history, h.rev, vm, context);
            world.check();
            history.check();
            if (auto ec = std::get_if<std::error_code>(&result))
                throw Invalid(ec->message());
            auto &requests = std::get<RequestsResult>(result);
            apply(end, requests.state_diff);
            for (auto &req : requests.requests)
                out.requests.push_back(std::move(req));
        }
    }
    if (amsterdam) {
        auto bal = builder.build();
        // Hegotá devnet 1 allows 12,000 extra entries for system contracts.
        const auto extra = bogota && !c.legacy_queues ? 12000 * BlockAccessList::GAS_PER_ITEM : 0;
        require(!bal.exceeds_gas_limit(uint64_t(h.gas_limit) + extra), "access list budget");
        out.bal = bal.rlp_encode();
    }
    auto used = h.gas_limit - std::min(regular, state_left);
    auto blob_used = max_blob_gas_per_block(bp) - blobs;
    auto bloom = compute_bloom_filter(receipts);
    auto requests = calculate_requests_hash(out.requests);
    if (changed)
        world.collect_changed(*changed);
    auto state_root = world.commit(jobs);
    auto receipt_root = receipt_task.valid() ? receipt_task.get() : ordered_root(out.receipts);
    if (build) {
        h.gas_used = used;
        h.bloom = bloom;
        if (h.rev >= Revision::CANCUN)
            h.blob_gas_used = blob_used;
        h.receipt_root = receipt_root;
        h.requests = requests;
        h.state_root = state_root;
        if (amsterdam)
            h.bal = digest(out.bal);
        h.hash = digest(h.encode());
        validate_header(h, parent, c);
        if (h.rev >= Revision::OSAKA)
            require(block.encoded_size() <= 8388608, "block too large");
    } else {
        require(h.gas_used == used, "gas used mismatch");
        require(h.blob_gas_used.value_or(0) == blob_used, "blob gas mismatch");
        require(View(h.bloom) == View(bloom), "logs bloom mismatch");
        if (!computed)
            verify_hash(receipt_root, h.receipt_root, "receipts root");
        if (h.rev >= Revision::PRAGUE)
            verify_hash(requests, h.requests, "requests");
        if (amsterdam)
            verify_hash(digest(out.bal), h.bal, "block access list");
        if (computed)
            *computed = {state_root, receipt_root};
        else
            verify_hash(state_root, h.state_root, "state root");
    }
    // Only persisted imports use this index. Validation and witness generation
    // always recover every sender from the signed transaction.
    if (!build && store.load && !store.code_reads) {
        out.senders.reserve(20 * txs.size());
        for (auto &tx : txs)
            out.senders.append(tx.sender.bytes, 20);
    }
    return out;
}

Result execute(Store &store, History &history, const Header &parent, Block &block, const Chain &chain,
               unsigned jobs, bool build) {
    return execute_block(store, history, parent, block, chain, jobs,
                         build ? Execution::Build : Execution::Import, nullptr);
}

Json replay_balance_changes(Store &store, History &history, const Header &parent, Block &block,
                            const Chain &chain, unsigned jobs) {
    std::unordered_set<Address> changed;
    execute_block(store, history, parent, block, chain, jobs, Execution::Import, nullptr, nullptr,
                  nullptr, &changed);
    // Compare verified roots, not individual transaction deltas. This also
    // accounts for system operations, withdrawals and deletion to zero.
    Json balances = Json::object();
    for (const auto &address : changed) {
        const auto before = read_account(store, parent.state_root, address).value_or(Record{});
        const auto after = read_account(store, block.h.state_root, address).value_or(Record{});
        if (before.info.balance != after.info.balance)
            balances[hex_data(address)] = qty(after.info.balance);
    }
    return balances;
}

Result HistorySenders::execute(Store &store, History &history, const Header &parent, Block &block,
                               const Chain &chain, unsigned jobs) const {
    return execute_block(store, history, parent, block, chain, jobs, Execution::Import, nullptr,
                         nullptr, this);
}

Result execute_pool(Store &store, History &history, const Header &parent, Block &block,
                    const Chain &chain, unsigned jobs) {
    return execute_block(store, history, parent, block, chain, jobs, Execution::Pool, nullptr);
}

Result EnginePayload::execute(Store &store, History &history, const Header &parent, const Chain &chain,
                              unsigned jobs) {
    // Only non-encoded execution context (parent timestamp and blob base
    // fee) is populated on import. The builder never gets this object.
    return execute_block(store, history, parent, input, chain, jobs, Execution::Import, nullptr, this);
}

StatelessRoots execute_stateless(Block &block, View witness, const Chain &chain, unsigned jobs) {
    // Geth core/stateless.ExtWitness encodes [headers, codes, state, keys].
    // No local chain, parent lookup or state fallback is available on this path.
    auto fields = single_list(witness);
    auto encoded = sublist(fields);
    std::vector<Header> headers;
    while (!encoded.empty()) {
        require(headers.size() < 256, "too many witness headers");
        headers.push_back(Header::decode(take(encoded).raw, chain));
    }
    require(!headers.empty(), "missing witness parent");
    std::sort(headers.begin(), headers.end(),
              [](const auto &a, const auto &b) { return a.number < b.number; });
    History history;
    history.oldest = headers.front().number;
    for (size_t i = 0; i < headers.size(); ++i) {
        const auto &h = headers[i];
        if (i)
            require(h.number > 0 && h.number - 1 == headers[i - 1].number &&
                        h.parent_hash == headers[i - 1].hash,
                    "disconnected witness headers");
        history.hashes.emplace(h.number, h.hash);
    }
    const auto &parent = headers.back();
    require(parent.hash == block.h.parent_hash && parent.gas_used <= parent.gas_limit,
            "invalid witness parent");

    Store store;
    store.witness_only = true;
    size_t remaining = 262144;
    for (unsigned part = 0; part < 3; ++part) {
        auto items = sublist(fields);
        while (!items.empty()) {
            require(remaining != 0, "too many witness entries");
            --remaining;
            auto item = take(items);
            require(!item.is_list, "invalid witness entry");
            // Keys are optional metadata. Codes and trie nodes are always
            // addressed by the actual hash of the bytes supplied.
            if (part != 2)
                store.known.try_emplace(digest(item.payload), item.payload);
        }
    }
    require(fields.empty(), "unexpected witness fields");
    StatelessRoots roots{};
    execute_block(store, history, parent, block, chain, jobs, Execution::Import, &roots);
    return roots;
}
} // namespace eth
