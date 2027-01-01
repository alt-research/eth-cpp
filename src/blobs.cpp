#include "bogota.hpp"
#include "cells.hpp"
#include "engine_error.hpp"
#include "node.hpp"
#include "filters.hpp"
#include "frame.hpp"
#include "pool_limits.hpp"
#include <ckzg.h>
#include <cstring>
#include <ctime>
#include <unordered_set>
#include <openssl/sha.h>

namespace eth {
namespace {
#include "kzg_settings.hpp"
struct Setup {
    KZGSettings data{};
    Setup() {
        if (load_trusted_setup(&data, g1_monomial, sizeof(g1_monomial), g1_lagrange,
                               sizeof(g1_lagrange), g2_monomial, sizeof(g2_monomial), 0) != C_KZG_OK)
            throw Missing("KZG setup unavailable");
    }
    ~Setup() { free_trusted_setup(&data); }
};
const KZGSettings *settings() {
    static const Setup setup;
    return &setup.data;
}
constexpr size_t displaced_cap = 16000000;
constexpr size_t max_hashes = 128;
constexpr size_t proof_bytes = 48;
static_assert(sizeof(Bytes48) == proof_bytes);
static_assert(sizeof(Cell) == 2048 && CELLS_PER_EXT_BLOB == 128);
void check_kzg(C_KZG_RET rc) {
    if (rc == C_KZG_BADARGS)
        throw Invalid("malformed blob or proof");
    if (rc != C_KZG_OK)
        throw Missing("KZG operation failed");
}
View element(View &items, size_t size) {
    auto e = take(items);
    require(!e.is_list && e.payload.size() == size, "invalid sidecar element");
    return e.payload;
}
// The network representation prepends a nested signed envelope. Keep the
// consensus transaction for hashing and execution. Never accept a partial blob.
PoolTx unpack(bytes raw, Revision rev) {
    require(!raw.empty() && raw.size() <= 4 * 1024 * 1024, "transaction size");
    PoolTx result;
    if (raw.front() == 3 || raw.front() == 6) {
        auto body = single_list(View{raw}.substr(1));
        auto signed_tx = take(body);
        if (signed_tx.is_list) {
            require(rev >= Revision::CANCUN, "premature sidecar");
            if (rev >= Revision::OSAKA) {
                uint64_t version;
                require(rlp::decode(body, version) && version == 1, "require cell proof wrapper v1");
            }
            result.raw.push_back(raw.front());
            result.raw += signed_tx.raw;
            result.wrapper = std::move(raw);
        }
    }
    if (result.wrapper.empty())
        result.raw = std::move(raw);
    return result;
}
Hash versioned_hash(View commitment) {
    Hash hash{};
    SHA256(commitment.data(), commitment.size(), hash.bytes);
    hash.bytes[0] = 1;
    return hash;
}

// Raw pool admission and RPC preparation verify the same proof formats.
// Only pool entries need to retain the cells for later Engine and ETH requests.
void verify_proofs(BlobData &out, const Blob &blob, const Bytes48 &commitment, bool cells, auto next,
                   bool retain_cells) {
    bool ok = false;
    if (!cells) {
        const Bytes48 proof = next();
        check_kzg(verify_blob_kzg_proof(&ok, &blob, &commitment, &proof, settings()));
        out.proofs.assign(proof.bytes, proof_bytes);
    } else {
        constexpr size_t count = CELLS_PER_EXT_BLOB;
        auto data = std::make_unique<Cell[]>(count);
        std::array<Bytes48, count> cs, ps;
        std::array<uint64_t, count> indices;
        cs.fill(commitment);
        for (size_t i = 0; i < count; ++i) {
            ps[i] = next();
            indices[i] = i;
        }
        check_kzg(compute_cells_and_kzg_proofs(data.get(), nullptr, &blob, settings()));
        check_kzg(verify_cell_kzg_proof_batch(&ok, cs.data(), indices.data(), data.get(), ps.data(),
                                              count, settings()));
        out.proofs.assign(reinterpret_cast<const uint8_t *>(ps.data()), count * sizeof(Bytes48));
        if (retain_cells)
            out.cells.assign(reinterpret_cast<const uint8_t *>(data.get()), count * sizeof(Cell));
    }
    require(ok, "invalid blob proof");
}

void generate_proofs(BlobData &out, const Blob &blob, const Bytes48 &commitment, bool cells) {
    if (cells) {
        std::array<Bytes48, CELLS_PER_EXT_BLOB> proofs;
        check_kzg(compute_cells_and_kzg_proofs(nullptr, proofs.data(), &blob, settings()));
        out.proofs.assign(reinterpret_cast<const uint8_t *>(proofs.data()),
                          proofs.size() * sizeof(Bytes48));
    } else {
        Bytes48 proof;
        check_kzg(compute_blob_kzg_proof(&proof, &blob, &commitment, settings()));
        out.proofs.assign(proof.bytes, proof_bytes);
    }
}

bytes sidecar_data(const Json &value, size_t size) {
    require(value.is_string() && str(value).size() == 2 + size * 2 && str(value).starts_with("0x"),
            "invalid sidecar data");
    return data_of(value);
}
void verify_sidecar(PoolTx &tx, const std::vector<Hash> &hashes, Revision rev) {
    if (hashes.empty()) {
        require(tx.wrapper.empty(), "unexpected blob sidecar");
        return;
    }
    require(!tx.wrapper.empty(), "missing blob sidecar");
    auto body = single_list(View{tx.wrapper}.substr(1));
    take(body);
    const bool cells = rev >= Revision::OSAKA;
    if (cells)
        take(body);
    auto blobs = sublist(body), commitments = sublist(body), proofs = sublist(body);
    require(body.empty(), "trailing sidecar fields");
    auto blob = std::make_unique<Blob>();
    for (auto hash : hashes) {
        auto raw = element(blobs, sizeof(Blob));
        auto c = element(commitments, proof_bytes);
        require(hash == versioned_hash(c), "commitment does not match transaction");
        std::copy(raw.begin(), raw.end(), blob->bytes);
        auto &out = tx.blobs.emplace_back();
        out.hash = hash;
        out.blob = bytes{raw};
        out.commitment = bytes{c};
        auto next = [&] { return fixed<Bytes48>(element(proofs, proof_bytes)); };
        verify_proofs(out, *blob, fixed<Bytes48>(c), cells, next, true);
    }
    require(blobs.empty() && commitments.empty() && proofs.empty(), "extra sidecar elements");
}
// EIP-8141 distinguishes an invalid peer payload from rejection by our
// pool. Verify the signed bytes and sidecar even when policy stops admission
// before the prefix runs. Only the latter rejection keeps the session open.
[[noreturn]] void reject_peer_frame(PoolTx &tx, const Header &head, const Chain &chain,
                                    const char *reason) {
    const auto hashes = check_frame_peer_payload(tx.raw, chain.id);
    require(hashes.size() <= chain.at(head.timestamp).blob.max, "too many blobs");
    verify_sidecar(tx, hashes, head.rev);
    throw RpcError(-32000, reason);
}
#ifdef ETHCPP_BOGOTA
// LEVM reports pool rejections as text. Before reporting a nonce gap,
// recheck the admission prefix and proofs on this rejected request only.
bool can_check_frame_nonce(const Invalid &, View raw, const Header &head) try {
    auto info = frame_info(raw, &head, true);
    const auto limit = uint64_t(head.gas_limit);
    if (info.chain != head.chain_id || (info.gas > limit && !frame_fits_pool_gas(raw, limit)))
        return false;
    check_frame_peer_payload(raw, head.chain_id);
    return true;
} catch (const Invalid &) {
    return false;
}
#else
bool can_check_frame_nonce(const Invalid &e, View, const Header &) {
    const auto *cause = dynamic_cast<const FrameValidationError *>(&e);
    return cause && cause->reason == make_error_code(NONCE_TOO_HIGH);
}
#endif
void append_proofs(Json &proofs, const BlobData &item) {
    for (size_t pos = 0; pos < item.proofs.size(); pos += proof_bytes)
        proofs.push_back(hex_data(View{item.proofs}.substr(pos, proof_bytes)));
}
std::vector<Hash> requested_hashes(const Json &args, size_t arity) {
    require(args.size() == arity && args.at(0).is_array(), "invalid blob arguments");
    if (args.at(0).size() > max_hashes)
        throw RpcError(-38004, "Too large request");
    std::vector<Hash> requested;
    requested.reserve(args.at(0).size());
    for (auto &id : args.at(0)) {
        require(id.is_string() && str(id).size() == 66 && str(id).starts_with("0x"),
                "expected 32-byte versioned hash");
        requested.push_back(field<Hash>(id));
    }
    return requested;
}
enum class ProofFormat { Any, Blob, Cells };
auto lookup_blobs(const std::vector<Hash> &requested, const std::deque<PoolTx> &pool,
                  const std::deque<PoolTx> &recent, ProofFormat format) {
    // Index at most the requested hashes. Preserve the pool's priority over
    // the mined cache, and stop once every distinct hash has a match.
    std::unordered_map<Hash, const BlobData *> found;
    found.reserve(requested.size());
    for (const auto &hash : requested)
        found.try_emplace(hash, nullptr);
    auto missing = found.size();
    for (const auto *entries : {&pool, &recent}) {
        for (const auto &tx : *entries) {
            if (!missing)
                return found;
            for (const auto &item : tx.blobs) {
                if (format != ProofFormat::Any && (format == ProofFormat::Blob) != item.cells.empty())
                    continue;
                auto it = found.find(item.hash);
                if (it != found.end() && !it->second) {
                    it->second = &item;
                    --missing;
                }
            }
        }
    }
    return found;
}
} // namespace

Json TransactionSidecar::prepare(const Json &input, Revision rev) {
    const auto &raw = input.at("blobs");
    const size_t count = raw.size();
    const bool cells = rev >= Revision::OSAKA;
    const bool supplied = input.contains("commitments");
    const bool hashes = input.contains("blobVersionedHashes");
    require(supplied == input.contains("proofs"), "expected both commitments and proofs");
    auto matching = [&](const char *name, size_t n) {
        const auto &items = input.at(name);
        return items.is_array() && items.size() == n;
    };
    if (hashes)
        require(matching("blobVersionedHashes", count), "blob hash count mismatch");
    bool legacy = false;
    if (supplied) {
        require(matching("commitments", count), "commitment count mismatch");
        legacy = cells && matching("proofs", count);
        require(legacy || matching("proofs", cells ? count * CELLS_PER_EXT_BLOB : count),
                "proof count mismatch");
    }

    auto result = Json::array();
    auto blob = std::make_unique<Blob>();
    blobs.reserve(count);
    size_t proof = 0;
    for (size_t i = 0; i < count; ++i) {
        auto &out = blobs.emplace_back();
        out.blob = sidecar_data(raw[i], sizeof(Blob));
        std::copy(out.blob.begin(), out.blob.end(), blob->bytes);
        Bytes48 commitment;
        if (supplied) {
            out.commitment = sidecar_data(input.at("commitments")[i], proof_bytes);
            commitment = fixed<Bytes48>(out.commitment);
        } else {
            check_kzg(blob_to_kzg_commitment(&commitment, blob.get(), settings()));
            out.commitment.assign(commitment.bytes, proof_bytes);
        }
        out.hash = versioned_hash(out.commitment);
        if (hashes)
            require(out.hash == fixed<Hash>(sidecar_data(input.at("blobVersionedHashes")[i], 32)),
                    "commitment does not match transaction");
        if (supplied) {
            auto next = [&] {
                return fixed<Bytes48>(sidecar_data(input.at("proofs")[proof++], proof_bytes));
            };
            verify_proofs(out, *blob, commitment, cells && !legacy, next, false);
        }
        // Upgrade legacy proofs after Osaka only after validating the original.
        if (!supplied || legacy)
            generate_proofs(out, *blob, commitment, cells);
        result.push_back(hex_data(out.hash));
    }
    return result;
}

Json TransactionSidecar::result(View raw, const Transaction &tx) const {
    auto shown = transaction_json(raw, tx);
    if (blobs.empty())
        return {{"raw", hex_data(raw)}, {"tx", std::move(shown)}};

    // The network wrapper nests the canonical RLP list, without its type byte.
    // Neither the transaction hash nor the signing preimage covers the wrapper.
    bytes data, commitments, proofs;
    auto &shown_blobs = shown["blobs"];
    auto &shown_commitments = shown["commitments"];
    auto &shown_proofs = shown["proofs"];
    for (const auto &item : blobs) {
        data += rlp::encode(item.blob);
        commitments += rlp::encode(item.commitment);
        for (size_t pos = 0; pos < item.proofs.size(); pos += proof_bytes)
            proofs += rlp::encode(item.proofs.substr(pos, proof_bytes));
        shown_blobs.push_back(hex_data(item.blob));
        shown_commitments.push_back(hex_data(item.commitment));
        append_proofs(shown_proofs, item);
    }
    bytes fields{raw.substr(1)};
    if (blobs.front().proofs.size() > proof_bytes)
        fields += rlp::encode(uint64_t{1});
    fields += list(data);
    fields += list(commitments);
    fields += list(proofs);
    auto wrapper = bytes{raw.front()} + list(fields);
    return {{"raw", hex_data(wrapper)}, {"tx", std::move(shown)}};
}

// Use the same process-wide setup as admission and cell proof verification.
void wire::prepare_cell_verifier() {
    (void)settings();
}

// Check every selected cell in the batch before any partial state is shared.
// The signed transaction already bound each commitment to a versioned hash.
void wire::verify_columns(View envelope, const Custody &mask, const std::vector<Columns> &columns) {
    auto fields = single_list(envelope.substr(1));
    take(fields);    // signed transaction
    take(fields);    // wrapper version
    sublist(fields); // empty blobs
    auto commitments = sublist(fields), proofs = sublist(fields);
    auto cells = std::make_unique<Cell[]>(CELLS_PER_EXT_BLOB);
    std::array<Bytes48, CELLS_PER_EXT_BLOB> cs, ps;
    std::array<uint64_t, CELLS_PER_EXT_BLOB> indices;
    for (auto &blob : columns) {
        auto c = element(commitments, proof_bytes);
        size_t n = 0;
        for (size_t i = 0; i < blob.size(); ++i) {
            auto proof = element(proofs, proof_bytes);
            if (!mask.has(i))
                continue;
            require(blob[i].size() == sizeof(Cell), "wrong cell size");
            std::copy(c.begin(), c.end(), cs[n].bytes);
            std::copy(proof.begin(), proof.end(), ps[n].bytes);
            std::copy(blob[i].begin(), blob[i].end(), cells[n].bytes);
            indices[n++] = i;
        }
        bool ok = false;
        check_kzg(verify_cell_kzg_proof_batch(&ok, cs.data(), indices.data(), cells.get(), ps.data(), n,
                                              settings()));
        require(ok, "invalid partial cell proof");
    }
}

// EIP-7594 places the original blob in the first 64 cells. Recover only
// when some of those columns are missing. Check any additional columns
// against the reconstructed blob before normal full-sidecar verification.
bytes wire::recover_blob(const Columns &columns) {
    static_assert(sizeof(Blob) == CELLS_PER_BLOB * sizeof(Cell));
    std::array<uint64_t, CELLS_PER_BLOB> indices;
    auto input = std::make_unique<Cell[]>(CELLS_PER_BLOB);
    size_t n = 0;
    for (size_t i = 0; i < columns.size() && n < CELLS_PER_BLOB; ++i) {
        if (columns[i].empty())
            continue;
        require(columns[i].size() == sizeof(Cell), "wrong cell size");
        indices[n] = i;
        std::copy_n(columns[i].begin(), sizeof(Cell), input[n++].bytes);
    }
    require(n == CELLS_PER_BLOB, "not enough blob cells");
    auto blob = std::make_unique<Blob>();
    if (indices.back() < CELLS_PER_BLOB && std::none_of(columns.begin() + CELLS_PER_BLOB, columns.end(),
                                                        [](auto &c) { return !c.empty(); }))
        return bytes{reinterpret_cast<const uint8_t *>(input.get()), sizeof(Blob)};
    auto recovered = std::make_unique<Cell[]>(CELLS_PER_EXT_BLOB);
    if (indices.back() < CELLS_PER_BLOB) {
        std::memcpy(blob->bytes, input.get(), sizeof(Blob));
        check_kzg(compute_cells_and_kzg_proofs(recovered.get(), nullptr, blob.get(), settings()));
    } else {
        check_kzg(recover_cells_and_kzg_proofs(recovered.get(), nullptr, indices.data(), input.get(), n,
                                               settings()));
        std::memcpy(blob->bytes, recovered.get(), sizeof(Blob));
    }
    for (size_t i = indices.back() + 1; i < columns.size(); ++i)
        if (!columns[i].empty())
            require(View(columns[i]) == View(recovered[i].bytes, sizeof(Cell)),
                    "inconsistent blob cells");
    return bytes{blob->bytes, sizeof(Blob)};
}

Hash Node::admit(bytes wire, Admission mode, PoolOrigin origin, const Hash *expected) {
    const bool restore = mode == Admission::Restore;
    auto head = db.header(db.tag("latest"));
    auto rules = db.chain.at(head.timestamp);
    auto tx = unpack(std::move(wire), head.rev);
    // The 128 KiB signed-envelope cap is local pool policy. A larger
    // frame may still fit its consensus gas and network packet limits.
    if (tx.raw.size() > 131072) {
        require(expected && tx.raw.front() == 6, "oversized transaction");
        require(digest(tx.raw) == *expected, "wrong pooled transaction hash");
        reject_peer_frame(tx, head, db.chain, "oversized transaction");
    }
    tx.origin = origin;
    std::optional<FrameInfo> frame;
    if (tx.raw.front() == 6)
        frame = frame_info(tx.raw);
    const auto payload_hash = digest(tx.raw);
    require(!expected || payload_hash == *expected, "wrong pooled transaction hash");
    tx.id = frame ? frame->hash : payload_hash;
    auto store = db.state();
    if (head.rev >= Revision::CANCUN)
        head.blob_base_fee = compute_blob_gas_price(rules.blob, *head.excess_blob_gas);
    std::vector<Hash> hashes;
    uint64_t state_nonce;
    if (frame) {
        auto fields = single_list(View{tx.raw}.substr(1));
        for (unsigned i = 0; i < 5; ++i)
            take(fields);
        auto budget = sublist(fields);
        uint256 max_fee;
        require(rlp::decode_multi(budget, max_fee, tx.tip_cap) && budget.empty() &&
                    rlp::decode(fields, hashes) && fields.empty(),
                "invalid frame fee or blob fields");
        // A validated incumbent fixes the signed fields and proof lengths.
        // EIP-8141 drops duplicate IDs before running the prefix. Never
        // acknowledge another proof as the incumbent's network payload.
        if ((mode == Admission::Normal || mode == Admission::Immediate) && rules.bogota &&
            !db.chain.legacy_queues && frame->chain == db.chain.id) {
            for (const auto &known : pool) {
                if (!known.frame || known.id != tx.id)
                    continue;
                require(hashes.size() <= rules.blob.max, "too many blobs");
                if (known.wrapper != tx.wrapper)
                    verify_sidecar(tx, hashes, head.rev);
                if (known.network_id() != payload_hash)
                    throw RpcError(-32000, "frame transaction already known with different proof");
                return known.id;
            }
        }
        // The public validation prefix requires the sender to pay. Keep
        // nonces and replacement prices comparable to ordinary pool entries.
        tx.sender = frame->sender;
        tx.nonce = frame->nonce;
        tx.fee_cap = max_fee / frame->gas;
        tx.frame = std::make_unique<PoolTx::FrameTerms>(max_fee, frame->deadline, payload_hash);
        try {
            require(rules.bogota && !db.chain.legacy_queues, "premature frame transaction");
            auto history = db.history(head);
            validate_frame(store, history, head, rules.blob, tx.raw);
            const auto sender = read_account(store, head.state_root, frame->sender);
            state_nonce = sender ? sender->info.nonce : 0;
            require(sender.value_or(Record{}).info.balance >= max_fee,
                    "insufficient frame fee balance");
        } catch (const Invalid &e) {
            // EIP-8141 checks the current sender nonce after authenticating
            // the prefix. EIP-7966 reports a gap without admitting the frame.
            if (mode == Admission::Immediate && tx.nonce && rules.bogota &&
                !db.chain.legacy_queues && can_check_frame_nonce(e, tx.raw, head)) {
                const auto sender = read_account(store, head.state_root, frame->sender);
                const auto next = sender ? sender->info.nonce : 0;
                if (tx.nonce > next) {
                    require(hashes.size() <= rules.blob.max, "too many blobs");
                    verify_sidecar(tx, hashes, head.rev);
                    throw RpcError(6, "nonce gap", qty(next));
                }
            }
            if (!expected)
                throw;
            reject_peer_frame(tx, head, db.chain, e.what());
        }
    } else {
        auto signed_tx = signed_transaction(tx.raw, head.rev);
        require(!signed_tx.chain_id_protected() || signed_tx.chain_id == db.chain.id, "wrong chain id");
        World state(store, head.state_root);
        tx.sender = signed_tx.sender;
        tx.nonce = signed_tx.nonce;
        tx.gas_limit = signed_tx.gas_limit;
        tx.fee_cap = signed_tx.max_gas_price;
        tx.tip_cap = signed_tx.max_priority_gas_price;
        tx.blob_fee_cap = signed_tx.max_blob_gas_price;
        auto nonce = state.get_account(signed_tx.sender).value_or(StateView::Account{}).nonce;
        state.check();
        state_nonce = nonce;
        if (mode == Admission::Immediate && tx.nonce > nonce) {
            // Synchronous submissions cannot sit behind a gap. Include any
            // contiguous prefix already pending for this sender.
            std::unordered_set<uint64_t> pending_nonces;
            for (auto &item : pool)
                if (item.sender == tx.sender)
                    pending_nonces.insert(item.nonce);
            auto next = nonce;
            while (next < tx.nonce && pending_nonces.contains(next))
                ++next;
            if (next < tx.nonce)
                throw RpcError(6, "nonce gap", qty(next));
        }
        if (tx.nonce < nonce || tx.nonce == UINT64_MAX || tx.nonce - nonce > 1024)
            throw RpcError(-32000, "nonce outside pool window");
        // Check the remaining admission rules even for a future nonce. The
        // original envelope is untouched and will be validated at execution.
        signed_tx.nonce = nonce;
        // A transaction paying the next block's projected fee is eligible
        // even when the head was more expensive. Keep the current admission
        // floor when fees are rising. Proposals check the actual child fee.
        if (tx.fee_cap < head.base_fee && head.gas_used < head.gas_limit / 2)
            head.base_fee = calc_base_fee(head.gas_limit, head.gas_used, head.base_fee);
        auto checked = validate_transaction(state, head, signed_tx, head.rev, head.gas_limit,
                                            head.gas_limit, max_blob_gas_per_block(rules.blob));
        state.check();
        if (auto err = std::get_if<std::error_code>(&checked))
            throw RpcError(-32000, err->message());
        hashes.assign(signed_tx.blob_hashes.begin(), signed_tx.blob_hashes.end());
    }
    require(hashes.size() <= rules.blob.max, "too many blobs");
    verify_sidecar(tx, hashes, head.rev);
    auto journal = restore || mode == Admission::Reorg ? nullptr : db.events.lock();
    auto ready = journal ? journal->pending.lock() : nullptr;
    bool promoted = tx.nonce == state_nonce;
    bool successor = false;
    auto replaced = pool.end();
    for (auto it = pool.begin(); it != pool.end(); ++it) {
        if (it->id == tx.id)
            return tx.id;
        if (it->sender != tx.sender)
            continue;
        if (it->nonce == tx.nonce)
            replaced = it;
        else if (ready && it->nonce < tx.nonce && it->nonce + 1 == tx.nonce)
            promoted = ready->contains(it->id);
        else if (ready && it->nonce > tx.nonce && tx.nonce + 1 == it->nonce)
            successor = true;
    }
    if (replaced != pool.end()) {
        // A local bid cannot relax the replacement rule on a peer's entry.
        // Restore, reorg recovery, frames and blobs keep the network policy.
        const bool local = (mode == Admission::Normal || mode == Admission::Immediate) &&
                           origin == PoolOrigin::Local && replaced->origin == PoolOrigin::Local &&
                           !frame && replaced->raw.front() != 6 && tx.blobs.empty();
        const auto bump = local ? local_price_bump : default_price_bump;
        auto raised = [bump](uint256 now, uint256 old) {
            // floor(old * bump / 100) without overflowing a 256-bit price.
            return now > old && now - old >= (old / 100) * bump + (old % 100) * bump / 100;
        };
        // Pool policy doubles the minimum blob fee cap for type-3 replacements.
        // Halve the new bid to avoid overflowing a 256-bit old bid.
        const bool low_blob_fee = tx.raw.front() == 3 && replaced->raw.front() == 3 &&
                                  (tx.blob_fee_cap >> 1) < replaced->blob_fee_cap;
        // EIP-8141 compares total budgets between frames. Dividing by
        // their different gas limits can invert the order of the bids.
        const bool higher_fee = tx.frame && replaced->frame
                                    ? raised(tx.frame->max_fee, replaced->frame->max_fee)
                                    : raised(tx.fee_cap, replaced->fee_cap);
        if (!higher_fee || !raised(tx.tip_cap, replaced->tip_cap) ||
            tx.blobs.empty() != replaced->blobs.empty() || low_blob_fee)
            throw RpcError(-32000, "replacement transaction underpriced");
    }
    auto removed = replaced != pool.end() ? replaced->network().size() : 0;
    if (pool_bytes - removed + tx.network().size() > max_pool_bytes ||
        (replaced == pool.end() && pool.size() >= max_pool_entries)) {
        // The transaction and any sidecar have already passed validation.
        if (expected && frame)
            throw RpcError(-32000, "pool limit");
        throw Invalid("pool limit");
    }
    if (replaced != pool.end()) {
        db.import_group([&] {
            db.save_pending(replaced->id, {});
            if (!restore)
                db.save_pending(tx.id, tx.network(), origin);
        });
        if (ready)
            promoted = ready->erase(replaced->id) != 0;
        successor = false;
        pool_bytes -= removed;
        pool.erase(replaced);
    } else if (!restore)
        db.save_pending(tx.id, tx.network(), origin);
    pool_bytes += tx.network().size();
    tx.admitted = std::chrono::system_clock::now();
    pool.push_back(std::move(tx));
    ++pool_generation;
    if (!pending.empty())
        proposal_ready.notify_one();
    if (ready && promoted) {
        auto announce = [&](const PoolTx &entry) {
            if (ready->insert(entry.id).second)
                journal->add({ChainEvent::Pending, entry.id, entry.raw, entry.sender});
        };
        const auto &added = pool.back();
        announce(added);
        if (successor) {
            // A filled gap can promote a whole run. Keep the normal admission
            // path free of additional state reads and unrelated sender scans.
            std::vector<const PoolTx *> later;
            for (const auto &entry : pool)
                if (entry.sender == added.sender && entry.nonce > added.nonce)
                    later.push_back(&entry);
            std::sort(later.begin(), later.end(), [](auto a, auto b) { return a->nonce < b->nonce; });
            auto next = added.nonce;
            for (auto entry : later) {
                if (entry->nonce != ++next)
                    break;
                announce(*entry);
            }
        }
    }
    return pool.back().id;
}
void Node::recover_pool() {
    std::vector<Hash> stale;
    for (auto &[id, wire, origin] : db.pending_txs()) {
        try {
            if (db.transaction_block(id) == Hash{}) {
                if (admit(std::move(wire), Admission::Restore, origin) != id)
                    throw Missing("pool journal id mismatch");
                continue;
            }
        } catch (const Invalid &) {
        } catch (const RpcError &) {
        }
        stale.push_back(id);
    }
    // Forkchoice can commit before the pending journal is reconciled.
    // As in pool_remove, retire stale entries in one durable transaction.
    // Keep admission outside it because replacements own their transaction.
    if (!stale.empty())
        db.import_group([&] {
            for (const auto &id : stale)
                db.save_pending(id, {});
        });
}
namespace {
// Match Instant.ofEpochMilli(...).toString(), omitting a zero fraction.
std::string admission_time(std::chrono::system_clock::time_point time) {
    using namespace std::chrono;
    const auto whole = floor<seconds>(time);
    const auto epoch = system_clock::to_time_t(whole);
    const auto ms = duration_cast<milliseconds>(time - whole).count();
    std::tm utc{};
    char text[24];
    if (!gmtime_r(&epoch, &utc) || !std::strftime(text, sizeof(text), "%Y-%m-%dT%H:%M:%S", &utc))
        throw Missing("invalid pool admission time");
    std::string stamp{text};
    if (ms)
        stamp += "." + std::to_string(1000 + ms).substr(1);
    return stamp + "Z";
}

std::vector<const PoolTx *> ordered_pending(const std::deque<PoolTx> &pool, auto state_nonce) {
    std::vector<const PoolTx *> out;
    // Preserve the relative arrival slots of different senders. Within
    // each sender's slots, issue only a contiguous nonce prefix.
    struct Lane {
        std::vector<const PoolTx *> txs;
        size_t at = 0;
        uint64_t nonce = 0;
    };
    std::unordered_map<Address, Lane> lanes;
    for (auto &tx : pool)
        if (tx.sender)
            lanes[*tx.sender].txs.push_back(&tx);
    for (auto &[sender, lane] : lanes) {
        lane.nonce = state_nonce(sender);
        std::sort(lane.txs.begin(), lane.txs.end(), [](auto x, auto y) { return x->nonce < y->nonce; });
    }
    for (auto &tx : pool) {
        if (!tx.sender) {
            out.push_back(&tx);
            continue;
        }
        auto &lane = lanes.at(*tx.sender);
        auto next = lane.txs[lane.at++];
        if (next->nonce == lane.nonce) {
            ++lane.nonce;
            out.push_back(next);
        }
    }
    return out;
}
} // namespace
std::vector<const PoolTx *> Node::executable(const Header &parent) {
    if (pool.empty())
        return {};
    auto store = db.state();
    return ordered_pending(pool, [&](const Address &sender) {
        return read_account(store, parent.state_root, sender).value_or(Record{}).info.nonce;
    });
}
Json Node::pool_info(const std::string &method, const Json &params) {
    if (method == "txpool_inspect" || method == "txpool_besuStatistics" ||
        method == "txpool_besuTransactions")
        require(params.empty(), "no parameters expected");
    if (method == "txpool_besuStatistics") {
        const auto local = size_t(std::count_if(
            pool.begin(), pool.end(), [](const PoolTx &tx) { return tx.origin == PoolOrigin::Local; }));
        return Json{
            {"maxSize", max_pool_entries}, {"localCount", local}, {"remoteCount", pool.size() - local}};
    }
    if (method == "txpool_besuTransactions") {
        auto rows = Json::array();
        for (const auto &tx : pool)
            rows.push_back({{"hash", hex_data(tx.id)},
                            {"isReceivedFromLocalSource", tx.origin == PoolOrigin::Local},
                            {"addedToPoolAt", admission_time(tx.admitted)}});
        return rows;
    }
    auto ready = executable(db.header(db.tag("latest")));
    if (method == "txpool_status")
        return Json{{"pending", qty(ready.size())}, {"queued", qty(pool.size() - ready.size())}};
    if (method == "eth_pendingTransactions") {
        auto rows = Json::array();
        for (auto *tx : ready)
            rows.push_back(tx_json(tx->raw));
        return rows;
    }
    const bool single = method == "txpool_contentFrom";
    auto addr = single ? field<Address>(params.at(0)) : Address{};
    Json out{{"pending", Json::object()}, {"queued", Json::object()}};
    std::unordered_set<Hash> pending_ids;
    for (auto *tx : ready)
        pending_ids.insert(tx->id);
    for (auto &tx : pool) {
        auto row = tx_json(tx.raw);
        auto sender = field<Address>(row.at("from"));
        if (single && addr != sender)
            continue;
        auto &bucket = out[pending_ids.contains(tx.id) ? "pending" : "queued"];
        auto &by_nonce = single ? bucket : bucket[hex_data(sender)];
        auto nonce = std::to_string(u64(row.at("nonce")));
        by_nonce[nonce] = method == "txpool_inspect" ? Json(inspect_transaction(row)) : std::move(row);
    }
    return out;
}
void Node::pool_remove(std::vector<bytes> detached) {
    if (pool.empty() && displaced.empty() && detached.empty()) {
        pool_head = {};
        return;
    }
    const auto id = db.tag("latest");
    if (id == pool_head && displaced.empty())
        return;
    auto head = db.header(id);
    const auto finalized = db.header(db.tag("finalized")).number;
    auto store = db.state();
    std::unordered_map<Address, uint64_t> nonces;
    auto nonce = [&](const Address &sender) {
        auto [it, added] = nonces.try_emplace(sender);
        if (added)
            it->second = read_account(store, head.state_root, sender).value_or(Record{}).info.nonce;
        return it->second;
    };

    // A competing block can consume a nonce with a different transaction
    // (or through an authorization). Keep alternatives out of the pool until
    // a reorg frees the nonce. Finality can advance even at the same head.
    const bool reorg = !displaced.empty() && id != pool_head && head.parent_hash != pool_head &&
                       db.canonical(db.header(pool_head).number) != pool_head;
    // An alternative may remain blocked by a different transaction *later*
    // on this branch. Its old height is no longer a safe expiry checkpoint.
    if (reorg)
        for (auto &tx : displaced)
            tx.height = head.number;
    std::vector<std::pair<bytes, PoolOrigin>> retry;
    std::erase_if(displaced, [&](const DisplacedTx &tx) {
        if (reorg && nonce(tx.sender) <= tx.nonce)
            retry.emplace_back(tx.wire, tx.origin);
        else if (tx.height > finalized)
            return false;
        displaced_bytes -= tx.wire.size();
        return true;
    });
    if (id == pool_head)
        return;

    // The signed hash excludes the proof format. A stale wrapper would
    // otherwise shadow a valid resubmission under exactly the same hash.
    const auto usable_sidecar = [&](const PoolTx &tx) {
        return tx.blobs.empty() || (head.rev >= Revision::CANCUN &&
                                    (head.rev >= Revision::OSAKA) == !tx.blobs.front().cells.empty());
    };
    // EIP-8141 binds approval to the current head, including the sender's
    // storage, code and delegation. A matching nonce alone is insufficient.
    std::optional<Rules> rules;
    auto valid_frame = [&](const PoolTx &tx) {
        if (tx.frame->deadline < uint64_t(head.timestamp))
            return false;
        if (!rules) {
            rules = db.chain.at(head.timestamp);
            if (rules->bogota && !db.chain.legacy_queues)
                head.blob_base_fee = compute_blob_gas_price(rules->blob, *head.excess_blob_gas);
        }
        if (!rules->bogota || db.chain.legacy_queues || tx.blobs.size() > rules->blob.max)
            return false;
        try {
            auto sender = read_account(store, head.state_root, *tx.sender).value_or(Record{}).info;
            if (sender.nonce != tx.nonce || sender.balance < tx.frame->max_fee)
                return false;
            auto history = db.history(head);
            validate_frame(store, history, head, rules->blob, tx.raw);
            return true;
        } catch (const Invalid &) {
            return false;
        } catch (const Missing &) {
            // A local read or VM failure says nothing about the transaction.
            // Retain it for the next head. Proposal execution is still strict.
            return true;
        }
    };
    std::unordered_map<Hash, bool> removed;
    for (const auto &tx : pool) {
        const bool mined = db.transaction_block(tx.id) != Hash{};
        if (mined || !usable_sidecar(tx) ||
            (tx.frame ? !valid_frame(tx) : tx.sender && tx.nonce < nonce(*tx.sender)))
            removed.emplace(tx.id, mined);
    }
    if (!removed.empty()) {
        db.import_group([&] {
            for (const auto &[hash, _] : removed)
                db.save_pending(hash, {});
        });
        std::deque<PoolTx> kept;
        for (auto &tx : pool) {
            auto it = removed.find(tx.id);
            if (it == removed.end()) {
                kept.push_back(std::move(tx));
                continue;
            }
            pool_bytes -= tx.network().size();
            if (it->second && tx.origin == PoolOrigin::Local && head.number > finalized) {
                // Detached canonical blocks carry no admission metadata. Keep
                // only local hashes and never give them special pool priority.
                mined_local.push_back(tx.id);
                if (mined_local.size() > max_pool_entries)
                    mined_local.pop_front();
            }
            if (!it->second && head.number > finalized) {
                displaced_bytes += tx.network().size();
                displaced.push_back({*tx.sender, tx.nonce, head.number,
                                     std::move(tx.wrapper.empty() ? tx.raw : tx.wrapper), tx.origin});
                while (displaced_bytes > displaced_cap || displaced.size() > max_pool_entries) {
                    displaced_bytes -= displaced.front().wire.size();
                    displaced.pop_front();
                }
            } else if (it->second && !tx.blobs.empty()) {
                recent_count += tx.blobs.size();
                recent_blobs.push_back(std::move(tx));
                while (recent_count > 64) {
                    recent_count -= recent_blobs.front().blobs.size();
                    recent_blobs.pop_front();
                }
            }
        }
        pool.swap(kept);
    }
    pool_head = id;
    ++pool_generation; // A mined nonce can promote queued transactions, too.
    auto reinsert = [&](bytes wire, PoolOrigin origin) {
        try {
            admit(std::move(wire), Admission::Reorg, origin);
        } catch (const Invalid &) {
            // Sidecars, fees and account state must still pass normal admission.
        } catch (const RpcError &) {
        }
    };
    for (auto &[wire, origin] : retry)
        reinsert(std::move(wire), origin);
    std::unordered_set<Hash> local;
    if (!detached.empty())
        local.insert(mined_local.begin(), mined_local.end());
    for (auto &tx : detached) {
        auto hash = transaction_id(tx);
        if (db.transaction_block(hash) != Hash{})
            continue;
        auto old = std::find_if(recent_blobs.begin(), recent_blobs.end(),
                                [&](auto &entry) { return entry.id == hash && usable_sidecar(entry); });
        if (old != recent_blobs.end())
            tx = old->wrapper;
        else if (tx.front() == 3)
            continue;
        auto origin = local.contains(hash) ? PoolOrigin::Local : PoolOrigin::Remote;
        reinsert(std::move(tx), old != recent_blobs.end() ? old->origin : origin);
    }
    // Compare the final executable set only. A new head may fill gaps,
    // drop stale nonces or reinject competing replacements in one reset.
    if (auto journal = db.events.lock()) {
        if (auto ready = journal->pending.lock()) {
            EventLog::Pending current;
            for (auto *tx : ordered_pending(pool, nonce)) {
                if (!ready->contains(tx->id))
                    journal->add({ChainEvent::Pending, tx->id, tx->raw, tx->sender});
                current.insert(tx->id);
            }
            ready->swap(current);
        }
    }
}
Json Node::blob_bundle(const Block &block) const {
    Json commitments = Json::array(), proofs = Json::array(), blobs = Json::array();
    std::unordered_map<Hash, const PoolTx *> by_id;
    for (auto &tx : pool)
        if (!tx.blobs.empty())
            by_id.emplace(tx.id, &tx);
    if (!by_id.empty())
        for (auto &raw : block.txs) {
            if (raw.front() != 3 && raw.front() != 6)
                continue;
            auto it = by_id.find(transaction_id(raw));
            if (it == by_id.end())
                continue;
            for (auto &entry : it->second->blobs) {
                commitments.push_back(hex_data(entry.commitment));
                blobs.push_back(hex_data(entry.blob));
                append_proofs(proofs, entry);
            }
        }
    if (block.h.blob_gas_used != blobs.size() * 131072)
        throw Missing("incomplete proposal sidecars");
    return {{"blobs", std::move(blobs)},
            {"commitments", std::move(commitments)},
            {"proofs", std::move(proofs)}};
}
Json Node::has_blobs(const Json &args) const {
    const auto requested = requested_hashes(args, 1);
    const auto items = lookup_blobs(requested, pool, recent_blobs, ProofFormat::Any);
    auto out = Json::array();
    for (const auto &hash : requested)
        out.push_back(items.at(hash) != nullptr);
    return out;
}
Json Node::fetch_blobs(const Json &args, unsigned version) {
    const auto requested = requested_hashes(args, version == 4 ? 2 : 1);
    wire::Custody indices;
    if (version == 4)
        indices = wire::Custody::from_json(args.at(1));
    const auto head = db.header(db.tag("latest"));
    auto rev = head.rev;
    if (version == 1 && (rev < Revision::CANCUN || rev >= Revision::OSAKA))
        throw unsupported_fork(db.chain, EngineMethod::GetBlobs, version, uint64_t(head.timestamp));
    if (version >= 2 && (rev < Revision::OSAKA || !wanted.is_null()))
        return nullptr;
    if (!wanted.is_null())
        return Json::array_t(requested.size(), nullptr);
    const auto items = lookup_blobs(requested, pool, recent_blobs,
                                    version == 1 ? ProofFormat::Blob : ProofFormat::Cells);
    Json out = Json::array();
    for (const auto &hash : requested) {
        const auto *match = items.at(hash);
        if (!match) {
            if (version == 2)
                return nullptr;
            out.push_back(nullptr);
            continue;
        }
        const auto &item = *match;
        if (version == 1)
            out.push_back({{"blob", hex_data(item.blob)}, {"proof", hex_data(item.proofs)}});
        else if (version == 4) {
            auto cells = Json::array(), proofs = Json::array();
            for (size_t i = 0; i < CELLS_PER_EXT_BLOB; ++i) {
                if (!indices.has(i))
                    continue;
                cells.push_back(hex_data(View{item.cells}.substr(i * sizeof(Cell), sizeof(Cell))));
                proofs.push_back(hex_data(View{item.proofs}.substr(i * proof_bytes, proof_bytes)));
            }
            out.push_back({{"blob_cells", std::move(cells)}, {"proofs", std::move(proofs)}});
        } else {
            auto proofs = Json::array();
            append_proofs(proofs, item);
            out.push_back({{"blob", hex_data(item.blob)}, {"proofs", std::move(proofs)}});
        }
    }
    return out;
}
} // namespace eth
