#pragma once
#include "core.hpp"
#include <algorithm>
#include <array>

namespace eth {
// Only the outer list and the skipped item headers are needed. A normal
// take() needs the full payload in memory, even if it is never inspected.
// Each probe includes at most the tag and eight bytes of length.
template <class Read> int receipt_suffix_start(int size, uint64_t first, Read read) {
    auto advance = [&](int pos, bool outer) {
        const int left = size - pos;
        require(left > 0, "invalid RLP");
        std::array<uint8_t, 9> head;
        read(head.data(), std::min(left, int(head.size())), pos);
        const auto tag = head[0];
        require(!outer || tag >= 0xc0, "expected list");
        if (tag < 0x80)
            return pos + 1;
        const int length = tag & 0x3f;
        int prefix = 1;
        uint64_t payload = length;
        if (length > 55) {
            prefix += length - 55;
            require(prefix <= left && head[1] != 0, "invalid RLP");
            payload = 0;
            for (int i = 1; i < prefix; ++i)
                payload = (payload << 8) | head[i];
            require(payload > 55, "invalid RLP");
        }
        require(payload <= uint64_t(left - prefix), "invalid RLP");
        require(tag != 0x81 || head[1] >= 0x80, "invalid RLP");
        if (outer) {
            require(payload == uint64_t(left - prefix), "trailing RLP");
            return prefix;
        }
        return pos + prefix + int(payload);
    };
    auto pos = advance(0, true);
    while (first && pos < size) {
        pos = advance(pos, false);
        --first;
    }
    return pos;
}
} // namespace eth
