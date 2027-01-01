#pragma once
#include "trie.hpp"
#include <test/state/state.hpp>

namespace eth {
struct Record {
    StateView::Account info{0, {}, evmone::state::Account::EMPTY_CODE_HASH, false};
    Hash storage = EMPTY_MPT_HASH;
};
std::optional<Record> read_account(Store &, const Hash &, const Address &,
                                   std::vector<bytes> *proof = nullptr);
Bytes32 read_slot(Store &, const Hash &, const Bytes32 &, std::vector<bytes> *proof = nullptr);
Hash allocate(Store &, const Json &alloc);

// EVM callbacks are noexcept. Preserve the first storage failure and surface it
// at the transition boundary, even if the speculative result was a rejection.
class World final : public StateView {
    struct Cached {
        std::optional<Record> record;
        std::unordered_map<Bytes32, Bytes32> slots;
        std::unordered_map<Bytes32, Bytes32> dirty;
        bool changed = false;
    };
    Store &store;
    Hash root;
    mutable std::unordered_map<Address, Cached> accounts;
    mutable std::exception_ptr failure;
    Cached &access(const Address &) const;
    template <typename Fn> auto checked(Fn fn) const noexcept -> decltype(fn()) {
        if (!failure)
            try {
                return fn();
            } catch (...) {
                failure = std::current_exception();
            }
        return {};
    }

  public:
    World(Store &s, Hash r) : store(s), root(r) {}
    std::optional<Account> get_account(const Address &) const noexcept override;
    bytes get_account_code(const Address &) const noexcept override;
    void remember_code(const Hash &hash, View code) const noexcept override;
    Bytes32 get_storage(const Address &, const Bytes32 &) const noexcept override;
    void check() const {
        if (failure)
            std::rethrow_exception(failure);
    }
    void apply(const StateDiff &);
    // Capture address preimages before a receipt checkpoint clears the cache.
    void collect_changed(std::unordered_set<Address> &out) const {
        for (const auto &[addr, account] : accounts)
            if (account.changed)
                out.insert(addr);
    }
    void overrides(const Json &);
    // Include pending storage writes for one account without committing the world.
    std::optional<Record> account_record(const Address &) const;
    // Commit a pre-Byzantium receipt root and use it as the next transaction's base.
    Hash checkpoint();
    Hash commit(unsigned jobs = 1);
};
} // namespace eth
