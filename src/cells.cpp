#include "cells.hpp"
#include "peer.hpp"
#include "frame.hpp"
#include <bit>
#include <openssl/sha.h>

namespace eth::wire {
size_t Custody::count() const {
    size_t n = 0;
    for (auto byte : bits)
        n += std::popcount(byte);
    return n;
}
bytes Custody::encode() const {
    return rlp::encode(bytes{bits.data(), bits.size()});
}
Custody Custody::from_json(const Json &value) {
    Custody mask;
    require(value.is_string() && str(value).size() == 2 + 2 * mask.bits.size() &&
                str(value).starts_with("0x"),
            "expected 16-byte cell bitarray");
    auto raw = data_of(value);
    std::copy(raw.begin(), raw.end(), mask.bits.begin());
    return mask;
}
Custody Custody::read(View &fields, bool allow_nil) {
    auto item = take(fields);
    Custody mask;
    require(!item.is_list && fields.empty() &&
                (item.payload.size() == mask.bits.size() || (allow_nil && item.payload.empty())),
            "invalid cell mask");
    std::copy(item.payload.begin(), item.payload.end(), mask.bits.begin());
    return mask;
}

namespace {
bool available(const PoolTx &tx) {
    return !tx.blobs.empty() && !tx.blobs.front().cells.empty();
}
bytes wrapper(uint8_t kind, View signed_tx, const bytes &blobs, View tail) {
    bytes fields{signed_tx};
    fields += uint8_t{1}; // Osaka wrapper version
    fields += list(blobs);
    fields.append(tail);
    return bytes{kind} + list(fields);
}
} // namespace

View pooled_envelope(const PoolTx &tx, unsigned version, bytes &scratch) {
    if (version < 72 || tx.raw.front() != 3)
        return tx.network();
    if (!available(tx))
        return {};
    auto fields = single_list(tx.network().substr(1));
    auto signed_tx = take(fields);
    take(fields); // version
    take(fields); // blobs
    scratch = wrapper(tx.raw.front(), signed_tx.raw, {}, fields);
    return scratch;
}

bytes answer_cells(uint64_t request, View fields, const std::deque<PoolTx> &pool, size_t budget) {
    auto hashes = sublist(fields);
    auto mask = Custody::read(fields);
    bytes ids, groups;
    if (auto count = mask.count()) {
        std::unordered_map<Hash, const PoolTx *> pending;
        for (auto &tx : pool)
            if (available(tx))
                pending.emplace(tx.network_id(), &tx);
        for (unsigned i = 0; i < 64 && !hashes.empty(); ++i) {
            Hash id;
            require(rlp::decode(hashes, id), "bad GetCells hash");
            auto it = pending.find(id);
            if (it == pending.end())
                continue;
            // Respect the soft limit at transaction boundaries. A single
            // large group is allowed up to the hard RLPx packet limit.
            auto &blobs = it->second->blobs;
            auto next = ids.size() + groups.size() + blobs.size() * count * (2048 + 3) + 64;
            if ((!ids.empty() && next > budget) || next > max_message - 64)
                break;
            bytes flat;
            for (auto &blob : blobs)
                for (size_t j = 0; j < 128; ++j)
                    if (mask.has(j))
                        flat += rlp::encode(bytes{View(blob.cells).substr(j * 2048, 2048)});
            ids += rlp::encode(id);
            groups += list(flat);
            // Ethrex rejects repeated transaction hashes in Cells. Drop the
            // served entry from this request's index, preserving first-seen order.
            pending.erase(it);
        }
    }
    return list(rlp::encode(request) + list(ids) + list(groups) + mask.encode());
}

void CellCache::expire() {
    auto now = Clock::now();
    std::erase_if(pending, [&](const auto &item) {
        if (item.second.expires > now)
            return false;
        blobs -= item.second.columns.size();
        return true;
    });
}

Custody CellCache::missing(const Hash &id, Custody offered) {
    std::lock_guard guard(mutex);
    expire();
    if (auto it = pending.find(id); it != pending.end())
        for (size_t i = 0; i < offered.bits.size(); ++i)
            offered.bits[i] &= ~it->second.mask.bits[i];
    return offered;
}

void CellCache::erase(const Hash &id) {
    std::lock_guard guard(mutex);
    if (auto it = pending.find(id); it != pending.end()) {
        blobs -= it->second.columns.size();
        pending.erase(it);
    }
}

bool CellCache::merge(const Hash &id, const Custody &mask, std::vector<Columns> &batch) {
    // Each incomplete blob holds at most 63 cells. Bound cell data below
    // 8 MiB (64 * 63 * 2048), independently of session or transaction count.
    constexpr size_t max_blobs = 64, max_transactions = 32;
    std::lock_guard guard(mutex);
    expire();
    auto it = pending.find(id);
    if (it == pending.end()) {
        require(batch.size() <= max_blobs, "oversized partial cell batch");
        while (pending.size() >= max_transactions || blobs + batch.size() > max_blobs) {
            auto oldest = std::min_element(pending.begin(), pending.end(), [](auto &a, auto &b) {
                return a.second.expires < b.second.expires;
            });
            blobs -= oldest->second.columns.size();
            pending.erase(oldest);
        }
        auto n = batch.size();
        pending.emplace(id, Entry{mask, std::move(batch), Clock::now() + std::chrono::seconds(60)});
        blobs += n;
        return false;
    }
    auto &prior = it->second;
    require(prior.columns.size() == batch.size(), "inconsistent blob count");
    Custody combined = prior.mask;
    for (size_t i = 0; i < mask.bits.size(); ++i) {
        require(!(combined.bits[i] & mask.bits[i]), "duplicate cell delivery");
        combined.bits[i] |= mask.bits[i];
    }
    if (combined.count() >= 64) {
        // Retain the older verified cells until the full envelope passes
        // admission. A bad proof for an unrequested column cannot evict them.
        for (size_t b = 0; b < batch.size(); ++b)
            for (size_t j = 0; j < 128; ++j)
                if (prior.mask.has(j))
                    batch[b][j] = prior.columns[b][j];
        return true;
    }
    for (size_t b = 0; b < batch.size(); ++b)
        for (size_t j = 0; j < 128; ++j)
            if (mask.has(j))
                prior.columns[b][j] = std::move(batch[b][j]);
    prior.mask = combined;
    return false;
}

CellDownload::CellDownload(Hash hash, View raw, Custody offered, const Header &head, const Chain &chain)
    : remaining(offered), envelope(raw), id(hash) {
    require(head.rev >= Revision::OSAKA && (raw.front() == 3 || raw.front() == 6) && remaining.count(),
            "unavailable cell transaction");
    auto fields = single_list(raw.substr(1));
    auto body = take(fields);
    uint64_t version;
    // For frames, finish checking the payload and reconstructed sidecar
    // before applying the local 128 KiB pool limit in Node::admit.
    require(body.is_list && (raw.front() == 6 || body.raw.size() < 131072) &&
                rlp::decode(fields, version) && version == 1 && sublist(fields).empty(),
            "expected elided blob wrapper");
    auto commitments = sublist(fields), proofs = sublist(fields);
    auto payload = bytes{raw.front()} + bytes{body.raw};
    std::vector<Hash> hashes;
    if (raw.front() == 6)
        hashes = check_frame_peer_payload(payload, chain.id);
    else {
        auto tx = signed_transaction(payload, head.rev);
        require(tx.chain_id == chain.id, "wrong cell transaction chain");
        hashes = std::move(tx.blob_hashes);
    }
    auto n = hashes.size();
    require(fields.empty() && n && n <= chain.at(head.timestamp).blob.max &&
                raw.size() + n * 131076 + 8 <= (4 << 20),
            "invalid cell transaction");
    for (auto &hash : hashes) {
        auto commitment = take(commitments);
        require(!commitment.is_list && commitment.payload.size() == 48, "invalid cell commitment");
        Hash expected;
        SHA256(commitment.payload.data(), commitment.payload.size(), expected.bytes);
        expected.bytes[0] = 1;
        require(hash == expected, "cell commitment mismatch");
        for (size_t j = 0; j < 128; ++j) {
            auto proof = take(proofs);
            require(!proof.is_list && proof.payload.size() == 48, "invalid cell proof");
        }
    }
    require(commitments.empty() && proofs.empty(), "extra cell commitments or proofs");
    blob_count = n;
}

bytes CellDownload::query(uint64_t request_id) {
    ++rounds;
    request = request_id;
    return list(rlp::encode(request) + list(rlp::encode(id)) + remaining.encode());
}

std::optional<bytes> CellDownload::accept(View fields, CellCache &cache, bool &more) {
    more = false;
    uint64_t reply;
    require(rlp::decode(fields, reply) && reply == request, "unsolicited Cells response");
    auto hashes = sublist(fields), groups = sublist(fields);
    auto mask = Custody::read(fields);
    for (size_t i = 0; i < mask.bits.size(); ++i) {
        require((mask.bits[i] & ~remaining.bits[i]) == 0, "unrequested cell indices");
        remaining.bits[i] &= ~mask.bits[i];
    }
    if (hashes.empty()) {
        require(groups.empty(), "unsolicited cell data");
        return {};
    }
    Hash hash;
    require(rlp::decode(hashes, hash) && hash == id && hashes.empty(), "wrong Cells transaction");
    auto flat = sublist(groups);
    require(groups.empty(), "unexpected Cells groups");
    if (!mask.count()) {
        // Ethrex can retain the hash when no columns are available.
        require(flat.empty(), "extra cell data");
        return {};
    }
    std::vector<Columns> columns(blob_count);
    for (auto &blob : columns)
        for (size_t j = 0; j < blob.size(); ++j)
            if (mask.has(j)) {
                auto cell = take(flat);
                require(!cell.is_list && cell.payload.size() == 2048, "bad cell length");
                blob[j] = bytes(cell.payload);
            }
    require(flat.empty(), "extra cell data");
    if (mask.count() < 64) {
        verify_columns(envelope, mask, columns);
        if (!cache.merge(id, mask, columns)) {
            more = rounds < 8 && remaining.count();
            return {};
        }
    }
    bytes blobs;
    for (auto &blob : columns)
        blobs += rlp::encode(recover_blob(blob));
    auto parts = single_list(View(envelope).substr(1));
    auto body = take(parts);
    take(parts);
    take(parts);
    return wrapper(envelope.front(), body.raw, blobs, parts);
}
} // namespace eth::wire
