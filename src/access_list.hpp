#pragma once
#include "core.hpp"
#include <evmone/constants.hpp>
#include <optional>
#include <type_traits>

namespace eth::bal {
// EIP-7928 post-values are indexed by execution order. Snap needs only the
// last value, but the whole encoding must be checked, including old values.
template <class T> std::optional<T> last_change(View &row) {
    auto changes = sublist(row);
    std::optional<T> last;
    uint32_t previous = 0;
    while (!changes.empty()) {
        auto fields = sublist(changes);
        uint32_t index;
        require(rlp::decode(fields, index) && (!last || index > previous),
                "invalid block access list index");
        if constexpr (std::is_same_v<T, View>) {
            auto code = take(fields);
            require(!code.is_list && code.payload.size() <= MAX_CODE_SIZE_AMSTERDAM,
                    "invalid block access list code");
            last = code.payload;
        } else {
            T value;
            require(rlp::decode(fields, value), "invalid block access list value");
            last = value;
        }
        require(fields.empty(), "extra block access list change fields");
        previous = index;
    }
    return last;
}

// Visit one account at a time, emitting its writes before its metadata.
// Merge the two ordered key streams to check disjointness in constant space.
template <class Write, class Account> void visit(View encoded, Write write, Account account) {
    auto accounts = single_list(encoded);
    std::optional<Address> previous;
    while (!accounts.empty()) {
        auto fields = sublist(accounts);
        Address address;
        require(rlp::decode(fields, address) && (!previous || address > *previous),
                "unordered block access list accounts");
        previous = address;
        auto writes = sublist(fields);
        auto reads = sublist(fields);
        std::optional<uint256> last_read, last_write;
        auto next_read = [&] {
            uint256 key;
            require(rlp::decode(reads, key) && (!last_read || key > *last_read),
                    "invalid block access list storage reads");
            last_read = key;
        };
        while (!writes.empty()) {
            auto row = sublist(writes);
            uint256 key;
            require(rlp::decode(row, key) && (!last_write || key > *last_write),
                    "unordered block access list storage changes");
            last_write = key;
            while (!reads.empty() && (!last_read || *last_read < key))
                next_read();
            require(!last_read || *last_read != key, "block access list read/write overlap");
            auto value = last_change<uint256>(row);
            require(value && row.empty(), "invalid block access list storage change");
            write(key, *value);
        }
        while (!reads.empty())
            next_read();
        auto balance = last_change<uint256>(fields);
        auto nonce = last_change<uint64_t>(fields);
        auto code = last_change<View>(fields);
        require(fields.empty(), "extra block access list account fields");
        account(address, balance, nonce, code);
    }
}

inline void validate(View encoded) {
    auto ignore = [](const auto &...) {};
    visit(encoded, ignore, ignore);
}
} // namespace eth::bal
