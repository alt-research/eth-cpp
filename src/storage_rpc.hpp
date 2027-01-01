#pragma once
#include "core.hpp"
#include <algorithm>

namespace eth {
// The address schema allows mixed-case digits but requires the 0x prefix.
// Check the width before decoding any caller-supplied data.
inline Address state_address(const Json &account) {
    const auto &hex = str(account);
    require(hex.size() == 42 && hex.starts_with("0x"), "invalid address");
    return field<Address>(account);
}

struct Store;
struct StoragePage {
    Address account;
    Hash origin{};
    uint64_t index, limit;

    explicit StoragePage(const Json &params) {
        require(params.size() == 5 && params[1].is_number_unsigned() &&
                    params[4].is_number_unsigned(),
                "expected block, transaction index, address, start key and result count");
        index = params[1].get<uint64_t>();
        limit = params[4].get<uint64_t>();
        require(limit <= 1024, "storage range exceeds 1024 entries");
        account = state_address(params[2]);
        const auto &key = str(params[3]);
        require(key.starts_with("0x") && key.size() <= 66 && key.size() % 2 == 0,
                "invalid storage start key");
        // The cursor is a prefix of the hashed trie path, not a slot number.
        auto start = data_of(params[3]);
        std::copy(start.begin(), start.end(), origin.bytes);
    }
    Json read(Store &, const Hash &state_root) const;
};

// execution-apis bytesMax32 permits 0..64 hex digits, including leading
// zeros and odd lengths. Keep the fast byte decoder for full-width keys.
inline Bytes32 storage_slot(const Json &value, bool describe_error = true) {
    const auto &s = str(value);
    try {
        require(s.starts_with("0x") && s.size() <= 66, "invalid storage key");
        if (s.size() == 66)
            return field<Bytes32>(value);
        // intx parses a zero-terminated string. All characters in the JSON
        // value must participate in the slot lookup.
        require(s.find('\0') == std::string::npos, "invalid storage key");
        return s.size() == 2 ? Bytes32{} : intx::be::store<Bytes32>(quantity(value));
    } catch (const Invalid &) {
        if (!describe_error)
            throw;
        // eth_getStorageAt and eth_getProof use the same geth diagnostic.
        // Bound the echoed key so a large request cannot produce a large error.
        std::string why = s.size() > 66 ? "storage key too long (want at most 32 bytes)"
                                        : "invalid hex in storage key";
        if (s.size() <= 130)
            why += ": " + value.dump();
        throw Invalid(why);
    }
}

struct StorageRequest {
    enum class Kind { Values, Proof, MultiProof };
    Address address;
    std::vector<Bytes32> slots;

    StorageRequest(const Json &account, const Json &keys, Kind kind = Kind::Values)
        : address(state_address(account)) {
        slots.reserve(keys.size());
        for (const auto &key : keys) {
            if (kind == Kind::MultiProof)
                require(str(key).size() == 66, "expected 32-byte storage key");
            slots.push_back(storage_slot(key, kind == Kind::Proof));
        }
    }
};
} // namespace eth
