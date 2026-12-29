#pragma once
#include "peer.hpp"
#include <span>

namespace eth::snap {
inline constexpr size_t window_bytes = 32 << 20;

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
