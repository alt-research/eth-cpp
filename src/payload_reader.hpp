#pragma once
#include "block.hpp"

namespace eth {
// Fixtures and ordinary block JSON also use these decoders but may carry
// unprefixed bytes or decimal numbers. Engine DATA and QUANTITY are stricter.
struct PayloadReader {
    bool rpc;
    // A V3 request outside Cancun still has to match ExecutionPayloadV3.
    static void check_v3_fields(const Json &payload);

    bytes data(const Json &j, size_t width = 0) const {
        if (!rpc)
            return data_of(j);
        const auto &text = str(j);
        if (!text.starts_with("0x") || (width && text.size() != 2 + 2 * width))
            throw PayloadFormatError("invalid payload DATA");
        try {
            return unhex(text);
        } catch (const Invalid &e) {
            throw PayloadFormatError(e.what());
        }
    }
    template <class T> T field(const Json &j) const { return fixed<T>(data(j, sizeof(T{}.bytes))); }
    uint64_t number(const Json &j, bool fee = false) const {
        if (!rpc)
            return u64(j);
        return payload_quantity(j, fee);
    }
    std::vector<Withdrawal> withdrawals(const Json &items) const {
        if (!items.is_array())
            throw PayloadFormatError("withdrawals array");
        std::vector<Withdrawal> out;
        out.reserve(items.size());
        for (const auto &w : items)
            out.push_back({number(w.at("index")), number(w.at("validatorIndex")),
                           field<Address>(w.at("address")), number(w.at("amount"))});
        return out;
    }
};
} // namespace eth
