#pragma once
#include "node.hpp"

namespace eth {
// Only the authenticated server owns this object. The execution node and
// public RPC listener can neither enumerate nor access the signing key.
class Wallet final {
    struct Signer;
    std::unique_ptr<Signer> signer;

  public:
    explicit Wallet(const std::string &path);
    ~Wallet();
    Wallet(const Wallet &) = delete;
    Wallet &operator=(const Wallet &) = delete;
    static bool handles(std::string_view method);
    Json request(Node &, std::string_view method, const Json &params) const;
};
} // namespace eth
