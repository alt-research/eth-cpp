#include "trie.hpp"
#include <array>
namespace eth {
const bytes &Store::get(const Hash &key) {
    if (auto it = writes.find(key); it != writes.end())
        return it->second;
    if (auto it = known.find(key); it != known.end())
        return it->second;
    if (base) {
        if (auto it = base->writes.find(key); it != base->writes.end())
            return it->second;
        if (auto it = base->known.find(key); it != base->known.end())
            return it->second;
    }
    if (!load)
        throw Missing("missing node or code " + hex_data(key));
    auto raw = load(key);
    if (digest(raw) != key)
        throw Missing("corrupt object " + hex_data(key));
    return known.emplace(key, std::move(raw)).first->second;
}
Hash Store::save(bytes value) {
    auto h = digest(value);
    writes.try_emplace(h, std::move(value));
    return h;
}
bytes nibbles(View key) {
    bytes out(key.size() * 2, 0);
    for (size_t i = 0; i < key.size(); ++i) {
        out[2 * i] = key[i] >> 4;
        out[2 * i + 1] = key[i] & 15;
    }
    return out;
}
namespace {
const bytes nil{0x80};
struct Node {
    bool branch = false, leaf = false;
    bytes path;
    View tail;
    std::array<View, 16> children{};
    explicit Node(View raw) {
        auto body = single_list(raw);
        auto first = take(body), second = take(body);
        if (body.empty()) {
            require(!first.is_list && !first.payload.empty() && first.payload.size() <= 33,
                    "bad trie path");
            auto flags = first.payload.front() >> 4;
            require(flags <= 3 && ((flags & 1) || !(first.payload.front() & 15)), "bad compact prefix");
            leaf = (flags & 2) != 0;
            path = nibbles(first.payload);
            path.erase(0, 2 - (flags & 1));
            require(leaf ? !second.is_list : !path.empty(), "bad short node");
            tail = second.raw;
        } else {
            branch = true;
            children[0] = first.raw;
            children[1] = second.raw;
            for (size_t i = 2; i < 16; ++i)
                children[i] = take(body).raw;
            // Account, storage and RLP-index keys are prefix-free.
            require(body == nil, "bad branch");
        }
    }
};
bytes compact(View p, bool leaf) {
    bool odd = p.size() % 2;
    bytes out{uint8_t((leaf ? 32 : 0) + (odd ? 16 + p.front() : 0))};
    for (size_t i = odd; i < p.size(); i += 2)
        out += uint8_t(p[i] * 16 + p[i + 1]);
    return rlp::encode(out);
}
View resolve(Store &s, View ref) {
    if (ref.size() == 33 && ref[0] == 0xa0)
        return s.get(fixed<Hash>(ref.substr(1)));
    require(!ref.empty() && ref.front() >= 0xc0 && ref.size() < 32, "bad node reference");
    return ref;
}
bytes link(Store &s, bytes raw) {
    if (raw.size() < 32)
        return raw;
    return rlp::encode(s.save(std::move(raw)));
}
bytes prefix(Store &s, View path, bytes ref) {
    if (path.empty() || ref == nil)
        return ref;
    Node n(resolve(s, ref));
    if (n.branch)
        return link(s, list(compact(path, false) + ref));
    bytes joined(path);
    joined += n.path;
    auto body = compact(joined, n.leaf);
    body += n.tail;
    return link(s, list(body));
}
// Partition a sorted batch once at each dirty branch. Untouched siblings remain opaque,
// including those omitted by a witness. Collapse a unary branch only after all edits.
bytes change(Store &s, View ref, std::span<const Edit> edits, size_t depth) {
    if (edits.empty())
        return bytes(ref);
    auto lo = View(edits.front().path).substr(depth);
    auto hi = View(edits.back().path).substr(depth);
    std::optional<Node> old;
    if (ref != nil)
        old.emplace(resolve(s, ref));
    if ((!old || old->leaf) && edits.size() == 1 && (!old || lo == old->path)) {
        if (edits.front().value.empty())
            return nil;
        return link(s, list(compact(lo, true) + rlp::encode(edits.front().value)));
    }
    size_t same = 0;
    while (same < lo.size() && same < hi.size() && lo[same] == hi[same] &&
           (!old || (same < old->path.size() && old->path[same] == lo[same])))
        ++same;
    if (same > 0) {
        bytes suffix = nil;
        if (old) {
            const auto path = View(old->path).substr(same);
            if (path.empty() && !old->leaf)
                suffix = old->tail;
            else {
                auto b = compact(path, old->leaf);
                b += old->tail;
                suffix = link(s, list(b));
            }
        }
        return prefix(s, lo.substr(0, same), change(s, suffix, edits, depth + same));
    }
    require(!lo.empty() && !hi.empty() && depth < 64, "key prefix in trie");
    std::array<View, 16> refs;
    refs.fill(nil);
    bytes split;
    if (old) {
        if (old->branch)
            refs = old->children;
        else {
            require(!old->path.empty(), "key extends leaf");
            auto rest = View(old->path).substr(1);
            if (rest.empty() && !old->leaf)
                split = old->tail;
            else {
                auto b = compact(rest, old->leaf);
                b += old->tail;
                split = link(s, list(b));
            }
            refs[old->path[0]] = split;
        }
    }
    bytes body;
    body.reserve(529);
    unsigned count = 0;
    uint8_t index = 0;
    bytes survivor;
    for (uint8_t i = 0; i < 16; ++i) {
        size_t n = 0;
        while (n < edits.size() && edits[n].path.size() > depth && edits[n].path[depth] == i)
            ++n;
        bytes next;
        auto child = refs[i];
        if (n) {
            next = change(s, child, edits.first(n), depth + 1);
            child = next;
            edits = edits.subspan(n);
        }
        if (child != nil && ++count == 1) {
            index = i;
            survivor = child;
        }
        body += child;
    }
    require(edits.empty(), "bad edit order");
    if (count == 0)
        return nil;
    // A deletion outside an extension may leave only the original edge. Its
    // child need not be in the witness and the original path is already canonical.
    if (count == 1 && old && !old->branch && index == old->path.front() && survivor == split)
        return bytes(ref);
    if (count == 1)
        return prefix(s, bytes{index}, std::move(survivor));
    body += nil;
    return link(s, list(body));
}
} // namespace
bytes lookup(Store &s, const Hash &root, View path, std::vector<bytes> *proof) {
    if (root == EMPTY_MPT_HASH)
        return {};
    View raw = s.get(root);
    bool first = true;
    for (;;) {
        // Embedded children are already contained in their parent's RLP.
        if (proof && (first || raw.size() >= 32))
            proof->emplace_back(raw);
        first = false;
        // A full branch of 16 hashed children occupies 529 payload bytes.
        // Most high-level lookups traverse several. Check the fixed layout before indexing.
        if (raw.size() == 532 && raw[0] == 0xf9 && raw[1] == 2 && raw[2] == 17 && raw.back() == 0x80) {
            bool full = true;
            for (unsigned i = 0; i < 16; ++i)
                full &= (raw[3 + i * 33] == 0xa0);
            if (full) {
                require(!path.empty() && path.front() < 16, "unexpected branch");
                raw = s.get(fixed<Hash>(raw.substr(4 + 33 * path.front(), 32)));
                path.remove_prefix(1);
                continue;
            }
        }
        Node node(raw);
        if (node.branch) {
            require(!path.empty(), "unexpected branch");
            auto ref = node.children[path.front()];
            path.remove_prefix(1);
            if (ref == nil)
                return {};
            raw = resolve(s, ref);
        } else {
            if (!path.starts_with(node.path))
                return {};
            path.remove_prefix(node.path.size());
            if (node.leaf) {
                if (!path.empty())
                    return {};
                return bytes(take(node.tail).payload);
            }
            raw = resolve(s, node.tail);
        }
    }
}
Hash update(Store &s, const Hash &root, std::vector<Edit> &entries) {
    if (entries.empty())
        return root;
    std::sort(entries.begin(), entries.end(), [](auto &a, auto &b) { return a.path < b.path; });
    for (size_t i = 1; i < entries.size(); ++i)
        require(entries[i - 1].path != entries[i].path, "duplicate key");
    auto ref = change(s, root == EMPTY_MPT_HASH ? nil : rlp::encode(root), entries, 0);
    if (ref == nil)
        return EMPTY_MPT_HASH;
    if (ref.size() < 32)
        return s.save(std::move(ref));
    return fixed<Hash>(View(ref).substr(1));
}
namespace {
// A fresh ordered trie is never queried. Reduce each completed subtree to
// its parent reference immediately instead of retaining all nodes in a Store.
struct Leaf {
    bytes path;
    View value;
};
bytes ordered_node(std::span<const Leaf> leaves, size_t depth) {
    auto lo = View(leaves.front().path).substr(depth);
    if (leaves.size() == 1)
        return list(compact(lo, true) + rlp::encode(leaves.front().value));

    auto child = [&](std::span<const Leaf> group, size_t n) {
        auto raw = ordered_node(group, depth + n);
        if (raw.size() < 32)
            return raw;
        return rlp::encode(digest(raw));
    };
    auto hi = View(leaves.back().path).substr(depth);
    size_t common = 0;
    while (common < lo.size() && common < hi.size() && lo[common] == hi[common])
        ++common;
    if (common)
        return list(compact(lo.substr(0, common), false) + child(leaves, common));

    bytes body;
    body.reserve(529);
    size_t slot = 0;
    // RLP-encoded integers are prefix-free, so every leaf has a next nibble here.
    while (!leaves.empty()) {
        auto digit = leaves.front().path[depth];
        size_t count = 1;
        while (count < leaves.size() && leaves[count].path[depth] == digit)
            ++count;
        body.append(digit - slot, 0x80);
        body += child(leaves.first(count), 1);
        slot = digit + 1;
        leaves = leaves.subspan(count);
    }
    body.append(17 - slot, 0x80);
    return list(body);
}
} // namespace
Hash ordered_root(const std::vector<bytes> &values) {
    if (values.empty())
        return EMPTY_MPT_HASH;
    std::vector<Leaf> leaves;
    leaves.reserve(values.size());
    auto append = [&](size_t i) {
        if (!values[i].empty())
            leaves.push_back({nibbles(rlp::encode(i)), values[i]});
    };
    // RLP(0) is 0x80. Its lexical position is after 1..127 and before 128.
    for (size_t i = 1; i < values.size() && i < 128; ++i)
        append(i);
    append(0);
    for (size_t i = 128; i < values.size(); ++i)
        append(i);
    return leaves.empty() ? EMPTY_MPT_HASH : digest(ordered_node(leaves, 0));
}
} // namespace eth
