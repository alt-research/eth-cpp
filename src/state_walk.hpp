#pragma once
#include "trie_node.hpp"
#include "world.hpp"

namespace eth::mpt {
// One object can represent both bytecode and a trie node. The pruning SQL
// uses role 0 to distinguish code markers from ordinary state rows.
enum class Role : int { Code = 0, State, Storage };

// A visitor can borrow immutable bytes, fill the scratch buffer, or stop
// descent at a previously visited or inherited hash by returning nullopt.
template <class Visit> void walk_state(View ref, Role role, size_t depth, Visit &visit) {
    if (ref == nil)
        return;
    require(depth <= 64, "invalid trie depth");
    bytes owned;
    if (ref.size() == 33 && ref.front() == 0xa0) {
        const auto id = fixed<Hash>(ref.substr(1));
        if (id == EMPTY_MPT_HASH && role != Role::Code)
            return;
        if (id == evmone::state::Account::EMPTY_CODE_HASH && role == Role::Code)
            return;
        auto value = visit(id, role, owned);
        if (!value || role == Role::Code)
            return;
        ref = *value;
    } else
        require(!ref.empty() && ref.size() < 32 && ref.front() >= 0xc0, "bad embedded node");
    TrieNode node(ref);
    if (node.branch) {
        for (auto child : node.children)
            walk_state(child, role, depth + 1, visit);
    } else if (!node.leaf)
        walk_state(node.tail, role, depth + node.path.size(), visit);
    else {
        require(depth + node.path.size() == 64, "invalid leaf depth");
        if constexpr (requires { visit.leaf(role); })
            visit.leaf(role);
        if (role != Role::State)
            return;
        auto fields = single_list(take(node.tail).payload);
        take(fields);
        take(fields);
        Hash storage, code;
        require(rlp::decode_multi(fields, storage, code) && fields.empty(), "bad state account");
        walk_state(rlp::encode(storage), Role::Storage, 0, visit);
        walk_state(rlp::encode(code), Role::Code, 0, visit);
    }
}
} // namespace eth::mpt
