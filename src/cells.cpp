#include "cells.hpp"
#include "peer.hpp"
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
    return tx.raw.front() == 3 && !tx.blobs.empty() && !tx.blobs.front().cells.empty();
}
bytes wrapper(View signed_tx, const bytes &blobs, View tail) {
    bytes fields{signed_tx};
    fields += uint8_t{1}; // Osaka wrapper version
    fields += list(blobs);
    fields.append(tail);
    return bytes{3} + list(fields);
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
    scratch = wrapper(signed_tx.raw, {}, fields);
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
                pending.emplace(tx.id, &tx);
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
        }
    }
    return list(rlp::encode(request) + list(ids) + list(groups) + mask.encode());
}

CellDownload::CellDownload(Hash hash, View raw, Custody offered, const Header &head, const Chain &chain)
    : remaining(offered), envelope(raw), id(hash) {
    require(head.rev >= Revision::OSAKA && raw.front() == 3 && remaining.count() >= 64,
            "unavailable cell transaction");
    auto fields = single_list(raw.substr(1));
    auto body = take(fields);
    uint64_t version;
    require(body.is_list && body.raw.size() < 131072 && rlp::decode(fields, version) && version == 1 &&
                sublist(fields).empty(),
            "expected elided blob wrapper");
    auto commitments = sublist(fields), proofs = sublist(fields);
    auto tx = signed_transaction(bytes{3} + bytes{body.raw}, head.rev);
    auto n = tx.blob_hashes.size();
    require(fields.empty() && tx.chain_id == chain.id && n && n <= chain.at(head.timestamp).blob.max &&
                raw.size() + n * 131076 + 8 <= (4 << 20),
            "invalid cell transaction");
    for (auto &hash : tx.blob_hashes) {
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
    columns.resize(n);
}

bytes CellDownload::query(uint64_t request_id) {
    ++rounds;
    request = request_id;
    return list(rlp::encode(request) + list(rlp::encode(id)) + remaining.encode());
}

std::optional<bytes> CellDownload::accept(View fields, bool &more) {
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
    require(rlp::decode(hashes, hash) && hash == id && hashes.empty() && mask.count(),
            "wrong Cells transaction");
    auto flat = sublist(groups);
    require(groups.empty(), "unexpected Cells groups");
    for (auto &blob : columns)
        for (size_t j = 0; j < blob.size(); ++j)
            if (mask.has(j)) {
                auto cell = take(flat);
                require(!cell.is_list && cell.payload.size() == 2048, "bad cell length");
                blob[j] = bytes(cell.payload);
            }
    require(flat.empty(), "extra cell data");
    auto &first = columns.front();
    if (std::count_if(first.begin(), first.end(), [](auto &c) { return !c.empty(); }) < 64) {
        more = rounds < 8 && remaining.count();
        return {};
    }
    bytes blobs;
    for (auto &blob : columns)
        blobs += rlp::encode(recover_blob(blob));
    auto parts = single_list(View(envelope).substr(1));
    auto body = take(parts);
    take(parts);
    take(parts);
    return wrapper(body.raw, blobs, parts);
}
} // namespace eth::wire
