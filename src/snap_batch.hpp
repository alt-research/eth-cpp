#pragma once
#include "peer.hpp"
#include <array>
#include <numeric>
#include <span>

namespace eth::snap {
inline constexpr size_t window_bytes = 32 << 20;
inline constexpr size_t window_blocks = Database::snapshot_window;

// Range proofs can produce tens of thousands of immutable objects. Group
// nearby keys before taking the node lock so separate commits rarely rewrite
// the same index pages. Every object stays whole, even above the byte target.
template <class Commit> void stage_objects(const Store &objects, Commit commit) {
    constexpr size_t count = 16384, budget = 4 << 20;
    // Partition by the first byte of the database key after its type prefix.
    std::array<size_t, 256> ends{};
    for (auto &[hash, value] : objects.writes)
        ++ends[hash.bytes[0]];
    std::partial_sum(ends.begin(), ends.end(), ends.begin());
    std::vector<const Data::value_type *> order(objects.writes.size());
    for (auto &entry : objects.writes)
        order[--ends[entry.first.bytes[0]]] = &entry;
    auto pending = std::span(order);
    while (!pending.empty()) {
        size_t n = 0, size = 0;
        while (n < pending.size() && n < count) {
            auto next = pending[n]->second.size();
            if (n && size + next > budget)
                break;
            size += next;
            ++n;
        }
        commit(pending.first(n));
        pending = pending.subspan(n);
        if (!pending.empty())
            std::this_thread::yield();
    }
}

// An honest peer can lack an older snapshot or a BAL in the requested
// window. That is distinct from serving data that fails verification.
struct Unavailable {};

// Stage each reply until all its commitments and the cumulative byte
// limit have been checked. Store the 0x80 placeholder as an absent
// entry. An empty BAL is a real one-byte list (0xc0).
struct Batch {
    std::vector<bytes> entries;
    size_t encoded_size = 0;
    std::vector<size_t> gaps() const {
        std::vector<size_t> result;
        for (size_t i = 0; i < entries.size(); ++i)
            if (entries[i].empty())
                result.push_back(i);
        return result;
    }
    bytes packet() const {
        if (encoded_size > wire::max_message)
            return {};
        bytes body;
        body.reserve(encoded_size);
        for (const auto &value : entries)
            body += value;
        auto reply = list(body);
        if (reply.size() > wire::max_message)
            return {};
        return reply;
    }
};
// Align windows to the target pivot so publication retains a full suffix.
// A cached packet can cross a boundary after a pivot change. Verify the
// entire packet first, then charge each entry to its own window.
struct Windows {
    size_t left;
    size_t available = window_bytes;

    size_t packet_budget(size_t count) const {
        const auto until_boundary = (left - 1) % window_blocks + 1;
        return count <= until_boundary ? available : window_bytes;
    }
    void consume(const Batch &batch) {
        require(!batch.entries.empty() && batch.entries.size() <= left, "invalid BAL progress");
        auto next = *this;
        for (auto &entry : batch.entries) {
            if (entry.size() > next.available)
                throw Unavailable{};
            next.available -= entry.size();
            if (--next.left % window_blocks == 0)
                next.available = window_bytes;
        }
        *this = next;
    }
};

inline Batch read_batch(View reply, std::span<const Header> headers, size_t budget,
                        std::span<const size_t> indices = {}) {
    require(reply.size() <= wire::max_message, "oversized snapshot access lists");
    Batch batch;
    const auto count = indices.empty() ? headers.size() : indices.size();
    batch.entries.reserve(count);
    auto rows = single_list(reply);
    while (!rows.empty()) {
        size_t i = batch.entries.size();
        require(i < count, "extra snapshot access list");
        auto item = take(rows);
        if (!item.is_list && item.payload.empty()) {
            batch.entries.emplace_back();
            continue;
        }
        auto &h = headers[indices.empty() ? i : indices[i]];
        require(item.is_list && digest(item.raw) == h.bal, "wrong snapshot access list");
        batch.encoded_size += item.raw.size();
        batch.entries.emplace_back(batch.encoded_size <= budget ? item.raw : View{});
    }
    if (batch.encoded_size > budget)
        throw Unavailable{};
    return batch;
}

} // namespace eth::snap
