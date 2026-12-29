#include "block.hpp"
#include <evmone/vm.hpp>
#include <evmone/vm_context.hpp>
#include <test/state/precompiles_libsecp256k1.hpp>
#include <test/state/system_contracts.hpp>
#include <test/state/bal.hpp>
namespace eth {
namespace {
// EIP-155 and EIP-2718. Keep the signed fields in their original canonical RLP.
Address sender(const Transaction &tx, View raw) {
    using namespace intx;
    constexpr auto half_order = 0x7fffffffffffffffffffffffffffffff5d576e7357a4501ddfe92f46681b20a0_u256;
    require(tx.s <= half_order, "high s");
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
    auto tx_root = ordered_root(block.txs);
    auto withdrawals = withdrawal_root(h.withdrawals);
    if (!build) {
        verify_hash(tx_root, h.tx_root, "transactions root");
        if (h.rev >= Revision::SHANGHAI)
            verify_hash(withdrawals, h.withdrawal_root, "withdrawals root");
    }
    std::vector<Transaction> txs(block.txs.size());
    parallel_for(txs.size(), txs.size() < 12 ? 1 : jobs, [&](size_t i) {
        auto tx = decode_transaction(block.txs[i]);
        require(tx.has_value(), "invalid transaction encoding");
        tx->sender = sender(*tx, block.txs[i]);
        txs[i] = std::move(*tx);
    });
    if (block.expected_blobs) {
        std::vector<Hash> hashes;
        for (auto &tx : txs)
            hashes.insert(hashes.end(), tx.blob_hashes.begin(), tx.blob_hashes.end());
        require(hashes == *block.expected_blobs, "blob versioned hashes");
    }
    thread_local VM vm;
    thread_local VMContext context;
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
    apply(0, system_call_block_start(world, h, history, h.rev, vm, context));
    int64_t regular = h.gas_limit, state_left = h.gas_limit, cumulative = 0;
    int64_t blobs = max_blob_gas_per_block(bp);
    std::vector<TransactionReceipt> receipts;
    receipts.reserve(txs.size());
    Result out;
    out.receipts.reserve(txs.size());
    for (size_t i = 0; i < txs.size(); ++i) {
        auto &tx = txs[i];
        auto valid = validate_transaction(world, h, tx, h.rev, regular, state_left, blobs);
        world.check();
        if (auto err = std::get_if<std::error_code>(&valid))
            throw Invalid("tx " + std::to_string(i) + " " + err->message());
        auto r = transition(world, h, history, tx, h.rev, vm, context,
                            std::get<TransactionProperties>(valid));
        apply(i + 1, r.state_diff);
        r.output = {};
        r.state_diff = {};
        regular -= r.block_gas_used - r.state_gas_used;
        state_left -= r.state_gas_used;
        blobs -= static_cast<int64_t>(tx.blob_gas_used());
        cumulative += r.gas_used;
        r.cumulative_gas_used = cumulative;
        out.receipts.push_back(rlp_encode(r));
        receipts.push_back(std::move(r));
    }
    const auto end = txs.size() + 1;
    apply(end, finalize(world, h.rev, h.coinbase, std::nullopt, {}, h.withdrawals));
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
    auto receipt_root = ordered_root(out.receipts);
    auto requests = calculate_requests_hash(out.requests);
    auto state_root = world.commit();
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
    return out;
}
} // namespace eth
