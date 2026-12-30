#pragma once
#include "trie_node.hpp"
#include "world.hpp"

namespace eth::mpt {
// One object can represent both bytecode and a trie node. The pruning SQL
// uses role 0 to distinguish code markers from ordinary state rows.
enum class Role : int { Code = 0, State, Storage };

template <class Visit> void walk_node(View raw, Role role, size_t depth, Visit &visit);

// Roots, code hashes and storage hashes are already decoded. Keep the
// visitor's scratch buffer alive until all borrowed child views are done.
template <class Visit> void walk_hash(const Hash &id, Role role, size_t depth, Visit &visit) {
    if (role == Role::Code ? id == evmone::state::Account::EMPTY_CODE_HASH : id == EMPTY_MPT_HASH)
        return;
    bytes owned;
    auto value = visit(id, role, owned);
    if (value && role != Role::Code)
        walk_node(*value, role, depth, visit);
}

template <class Visit> void walk_child(View ref, Role role, size_t depth, Visit &visit) {
    if (ref == nil)
        return;
    require(depth <= 64, "invalid trie depth");
    if (ref.size() == 33 && ref.front() == 0xa0)
        return walk_hash(fixed<Hash>(ref.substr(1)), role, depth, visit);
    require(!ref.empty() && ref.size() < 32 && ref.front() >= 0xc0, "bad embedded node");
    walk_node(ref, role, depth, visit);
}

template <class Visit> void walk_node(View ref, Role role, size_t depth, Visit &visit) {
    // Audits and pruning need only the depth, so skip unpacking each path.
    ParsedNode<false, false> node(ref);
    if (node.branch) {
        for (auto child : node.children)
            walk_child(child, role, depth + 1, visit);
    } else if (!node.leaf) {
        require(node.tail != nil, "empty extension child");
        walk_child(node.tail, role, depth + node.path, visit);
    } else {
        require(depth + node.path == 64, "invalid leaf depth");
        if constexpr (requires { visit.leaf(role); })
            visit.leaf(role);
        if (role != Role::State)
            return;
        auto fields = single_list(take(node.tail).payload);
        take(fields);
        take(fields);
        Hash storage, code;
        require(rlp::decode_multi(fields, storage, code) && fields.empty(), "bad state account");
        walk_hash(storage, Role::Storage, 0, visit);
        walk_hash(code, Role::Code, 0, visit);
    }
}

template <class Visit> void walk_state(const Hash &root, Visit &visit) {
    walk_hash(root, Role::State, 0, visit);
}
} // namespace eth::mpt
