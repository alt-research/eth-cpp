#include "block.hpp"
#include "interpreter.hpp"
#include <future>
#include <test/state/precompiles_libsecp256k1.hpp>
#include <test/state/system_contracts.hpp>
#include <test/state/bal.hpp>
namespace eth {
namespace {
// EIP-155 and EIP-2718. Keep the signed fields in their original canonical RLP.
Address sender(const Transaction &tx, View raw, Revision rev) {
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
    bytes payload(body.substr(0, body.size() - fields.size()));
    if (!typed && tx.chain_id_protected()) {
        payload += rlp::encode(tx.chain_id);
        payload += uint8_t(0x80);
        payload += uint8_t(0x80);
    }
    auto signed_bytes = list(payload);
    if (typed)
        signed_bytes.insert(signed_bytes.begin(), raw.front());
    auto hash = digest(signed_bytes);
    uint8_t sig[64], pub[64];
    intx::be::unsafe::store(sig, tx.r);
    intx::be::unsafe::store(sig + 32, tx.s);
    require(ecrecover_libsecp256k1(pub, hash.bytes, sig, typed ? tx.v == 1 : tx.v % 2 == 0),
            "bad transaction signature");
    auto key_hash = keccak256(pub);
    return fixed<Address>({key_hash.bytes + 12, 20});
}
void verify_hash(const Hash &actual, const Hash &expected, const char *name) {
    if (actual != expected)
        throw Invalid(std::string(name) + " computed " + hex_data(actual) + " expected " +
                      hex_data(expected));
}
} // namespace
Transaction signed_transaction(View raw, Revision rev) {
    auto tx = decode_transaction(raw);
    require(tx.has_value(), "invalid transaction encoding");
    tx->sender = sender(*tx, raw, rev);
    return std::move(*tx);
}
Result execute(Store &store, History &history, const Header &parent, Block &block, const Chain &c,
               unsigned jobs, bool build) {
    auto &h = block.h;
    if (!build)
        validate_header(h, parent, c);
    auto bp = c.at(h.timestamp).blob;
    h.parent_timestamp = parent.timestamp;
    history.hashes[parent.number] = parent.hash;
    const bool amsterdam = h.rev >= Revision::AMSTERDAM;
    if (h.rev >= Revision::CANCUN)
        h.blob_base_fee = compute_blob_gas_price(bp, *h.excess_blob_gas);
    auto tx_root = build ? Hash{} : ordered_root(block.txs);
    auto withdrawals = withdrawal_root(h.withdrawals);
    if (!build) {
        verify_hash(tx_root, h.tx_root, "transactions root");
        if (h.rev >= Revision::SHANGHAI)
            verify_hash(withdrawals, h.withdrawal_root, "withdrawals root");
    }
    std::vector<Transaction> txs(block.txs.size());
    parallel_for(txs.size(), txs.size() < 12 ? 1 : jobs,
                 [&](size_t i) { txs[i] = signed_transaction(block.txs[i], h.rev); });
    if (block.expected_blobs) {
        std::vector<Hash> hashes;
        for (auto &tx : txs)
            hashes.insert(hashes.end(), tx.blob_hashes.begin(), tx.blob_hashes.end());
        require(hashes == *block.expected_blobs, "blob versioned hashes");
    }
    auto &[vm, context] = interpreter();
    World world(store, parent.state_root), initial(store, parent.state_root);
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
    apply(0, system_call_block_start(world, h, history, h.rev, vm, context));
    int64_t regular = h.gas_limit, state_left = h.gas_limit, cumulative = 0;
    int64_t blobs = max_blob_gas_per_block(bp);
    std::vector<TransactionReceipt> receipts;
    receipts.reserve(txs.size());
    Result out;
    std::vector<bytes> selected;
    out.receipts.reserve(txs.size());
    for (size_t i = 0; i < txs.size(); ++i) {
        auto &tx = txs[i];
        auto valid = validate_transaction(world, h, tx, h.rev, regular, state_left, blobs);
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid)) {
            if (build)
                continue;
            throw Invalid("tx " + std::to_string(i) + " " + err->message());
        }
        auto r = transition(world, env, history, tx, h.rev, vm, context,
                            std::get<TransactionProperties>(valid));
        apply(receipts.size() + 1, r.state_diff);
        if (build) {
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
        if (h.rev < Revision::BYZANTIUM)
            r.post_state = world.commit();
        out.receipts.push_back(rlp_encode(r));
        receipts.push_back(std::move(r));
    }
    if (build) {
        block.txs = std::move(selected);
        tx_root = ordered_root(block.txs);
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
        // The EVM library's deposit decoder uses mainnet's contract. Filter by chain first.
        auto deposit = DEPOSIT_CONTRACT_ADDRESS;
        if (c.id == 11155111)
            deposit = 0x7f02c3e3c98b133055b8b348b2ac625669ed295d_address;
        if (deposit != DEPOSIT_CONTRACT_ADDRESS) {
            for (auto &r : receipts)
                for (auto &log : r.logs) {
                    if (log.addr == deposit)
                        log.addr = DEPOSIT_CONTRACT_ADDRESS;
                    else if (log.addr == DEPOSIT_CONTRACT_ADDRESS)
                        log.addr = {};
                }
        }
        auto deposits = collect_deposit_requests(receipts);
        require(deposits.has_value(), "malformed deposit");
        out.requests.push_back(std::move(*deposits));
        auto result = system_call_block_end(world, h, history, h.rev, vm, context);
        world.check();
        history.check();
        if (auto ec = std::get_if<std::error_code>(&result))
            throw Invalid(ec->message());
        auto &requests = std::get<RequestsResult>(result);
        apply(end, requests.state_diff);
        for (auto &req : requests.requests)
            out.requests.push_back(std::move(req));
    }
    if (amsterdam) {
        auto bal = builder.build();
        require(!bal.exceeds_gas_limit(h.gas_limit), "access list budget");
        out.bal = bal.rlp_encode();
    }
    auto used = h.gas_limit - std::min(regular, state_left);
    auto blob_used = max_blob_gas_per_block(bp) - blobs;
    auto bloom = compute_bloom_filter(receipts);
    auto requests = calculate_requests_hash(out.requests);
    auto state_root = world.commit(jobs);
    auto receipt_root = receipt_task.valid() ? receipt_task.get() : ordered_root(out.receipts);
    if (build) {
        h.tx_root = tx_root;
        h.withdrawal_root = withdrawals;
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
            require(block.encode().size() <= 8388608, "block too large");
    } else {
        require(h.gas_used == used, "gas used mismatch");
        require(h.blob_gas_used.value_or(0) == blob_used, "blob gas mismatch");
        require(View(h.bloom) == View(bloom), "logs bloom mismatch");
        verify_hash(receipt_root, h.receipt_root, "receipts root");
        if (h.rev >= Revision::PRAGUE)
            verify_hash(requests, h.requests, "requests");
        if (amsterdam)
            verify_hash(digest(out.bal), h.bal, "block access list");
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
} // namespace eth
