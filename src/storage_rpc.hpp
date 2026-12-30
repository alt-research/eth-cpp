#pragma once
#include "core.hpp"

namespace eth {
// execution-apis bytesMax32 permits 0..64 hex digits, including leading
// zeros and odd lengths. Keep the fast byte decoder for full-width keys.
inline Bytes32 storage_slot(const Json &value) {
    const auto &s = str(value);
    require(s.starts_with("0x") && s.size() <= 66, "invalid storage key");
    if (s.size() == 66)
        return field<Bytes32>(value);
    // intx parses a zero-terminated string. All characters in the JSON
    // value must participate in the slot lookup.
    require(s.find('\0') == std::string::npos, "invalid storage key");
    return s.size() == 2 ? Bytes32{} : intx::be::store<Bytes32>(quantity(value));
}

struct StorageRequest {
    enum class Kind { Values, Proof, MultiProof };
    Address address;
    std::vector<Bytes32> slots;

    StorageRequest(const Json &account, const Json &keys, Kind kind = Kind::Values) {
        require(str(account).size() == 42 && str(account).starts_with("0x"), "invalid address");
        address = field<Address>(account);
        slots.reserve(keys.size());
        for (const auto &key : keys) {
            if (kind == Kind::MultiProof)
                require(str(key).size() == 66, "expected 32-byte storage key");
            try {
                slots.push_back(storage_slot(key));
            } catch (const Invalid &) {
                if (kind != Kind::Proof)
                    throw;
                // Match geth's diagnostic for short invalid keys without echoing
                // an arbitrarily large request into the response.
                std::string why = str(key).size() > 66 ? "storage key too long (want at most 32 bytes)"
                                                       : "invalid hex in storage key";
                if (str(key).size() <= 130)
                    why += ": " + key.dump();
                throw Invalid(why);
            }
        }
    }
};
} // namespace eth
