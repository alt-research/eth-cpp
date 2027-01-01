#include "trie_node.hpp"
#include <bit>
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
    auto [entry, added] = known.emplace(key, std::move(raw));
    if (added)
        loaded_capacity += entry->second.capacity();
    return entry->second;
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
using mpt::nil;
using mpt::resolve;
using mpt::TrieNode;
// As in Ethrex's compact path encoder, pack into the caller's buffer.
void pack_path(uint8_t *out, View p, bool leaf) {
    const auto odd = p.size() % 2;
    out[0] = uint8_t((leaf ? 32 : 0) + (odd ? 16 + p.front() : 0));
    for (size_t i = 0; i < p.size() / 2; ++i)
        out[i + 1] = uint8_t(p[odd + 2 * i] * 16 + p[odd + 2 * i + 1]);
}
bytes compact(View p, bool leaf) {
    bytes out(1 + p.size() / 2, 0);
    pack_path(out.data(), p, leaf);
    return p.size() <= 1 ? std::move(out) : rlp::encode(out);
}
// The value of a transaction or receipt leaf may be large. Write its RLP
// once, without building an encoded value and copying it into another list.
void encode_leaf(View path, View value, bytes &node) {
    // Zero or one nibble fits in the flag byte, its own RLP string.
    // Longer paths have a separate string prefix, including long-form
    // lengths for callers supplying keys beyond the usual 64 nibbles.
    const auto packed_size = 1 + path.size() / 2;
    const auto key_prefix = packed_size == 1 ? bytes{}
                                             : rlp::internal::encode_length<0x80>(packed_size);
    auto prefix = value.size() == 1 && value.front() < 0x80
                      ? bytes{}
                      : rlp::internal::encode_length<0x80>(value.size());
    auto body_size = key_prefix.size() + packed_size + prefix.size() + value.size();
    const auto header = rlp::internal::encode_length<0xc0>(body_size);
    node.clear();
    node.reserve(header.size() + body_size);
    node += header;
    node += key_prefix;
    const auto start = node.size();
    node.resize(start + packed_size);
    pack_path(node.data() + start, path, true);
    node += prefix;
    node += value;
}
bytes encode_leaf(View path, View value) {
    bytes node;
    encode_leaf(path, value, node);
    return node;
}
bytes link(Store &s, bytes raw) {
    if (raw.size() < 32)
        return raw;
    return rlp::encode(s.save(std::move(raw)));
}
template <bool RawKeys> bytes prefix(Store &s, View path, bytes ref) {
    if (path.empty() || ref == nil)
        return ref;
    mpt::ParsedNode<RawKeys> n(resolve(s, ref));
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
template <bool RawKeys> bytes change(Store &s, View ref, std::span<const Edit> edits, size_t depth) {
    if (edits.empty())
        return bytes(ref);
    auto lo = View(edits.front().path).substr(depth);
    auto hi = View(edits.back().path).substr(depth);
    std::optional<mpt::ParsedNode<RawKeys>> old;
    if (ref != nil) {
        const auto raw = resolve(s, ref);
        if constexpr (!RawKeys) {
            // A full branch with at most 14 edits retains at least two hashes,
            // so it cannot collapse. Patch from the end to keep offsets stable
            // even when an updated child is deleted or becomes embedded.
            if (edits.size() <= 14 && depth < 64 && !lo.empty() && !hi.empty() &&
                hi.front() < 16 && mpt::full_branch(raw)) {
                bytes branch(raw);
                while (!edits.empty()) {
                    const auto child = edits.back().path[depth];
                    size_t first = edits.size() - 1;
                    while (first && edits[first - 1].path[depth] == child)
                        --first;
                    const auto offset = 3 + 33 * child;
                    auto next = change<false>(s, raw.substr(offset, 33), edits.subspan(first),
                                              depth + 1);
                    branch.replace(offset, 33, next);
                    edits = edits.first(first);
                }
                if (branch.size() != raw.size())
                    branch.replace(0, 3,
                                   rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(branch.size() - 3));
                return link(s, std::move(branch));
            }
        }
        old.emplace(raw);
    }
    if ((!old || old->leaf) && edits.size() == 1 && (!old || lo == old->path)) {
        if (edits.front().value.empty())
            return nil;
        return link(s, encode_leaf(lo, edits.front().value));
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
        return prefix<RawKeys>(s, lo.substr(0, same), change<RawKeys>(s, suffix, edits, depth + same));
    }
    require(depth < 64 && (RawKeys || (!lo.empty() && !hi.empty())), "key prefix in trie");
    std::array<View, 16> refs;
    refs.fill(nil);
    bytes split;
    if (old) {
        if (old->branch)
            refs = old->children;
        else if (!RawKeys || !old->path.empty()) {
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
    // A sorted batch places the branch's own value before all children.
    // Keep it as an encoded string, just like the tail of a leaf.
    View terminal = nil;
    bytes replacement;
    if constexpr (RawKeys) {
        if (lo.empty()) {
            replacement = rlp::encode(edits.front().value);
            terminal = replacement;
            edits = edits.subspan(1);
        } else if (old && (old->branch || old->path.empty())) {
            terminal = old->tail;
        }
    }
    bytes body;
    body.reserve(529);
    unsigned count = 0;
    uint8_t index = 0;
    for (uint8_t i = 0; i < 16; ++i) {
        size_t n = 0;
        while (n < edits.size() && edits[n].path.size() > depth && edits[n].path[depth] == i)
            ++n;
        bytes next;
        auto child = refs[i];
        if (n) {
            next = change<RawKeys>(s, child, edits.first(n), depth + 1);
            child = next;
            edits = edits.subspan(n);
        }
        if (child != nil && ++count == 1)
            index = i;
        body += child;
    }
    require(edits.empty(), "bad edit order");
    if constexpr (RawKeys) {
        if (terminal != nil) {
            // A value by itself is a leaf. A value and even one child
            // require a branch, since collapsing it would lose the value.
            if (count == 0)
                body = compact({}, true);
            body += terminal;
            return link(s, list(body));
        }
    }
    if (count == 0)
        return nil;
    if (count == 1) {
        // Each of the other 15 children is a single RLP empty string.
        const auto survivor = View(body).substr(index, body.size() - 15);
        // An unchanged extension can survive without its child in the witness.
        if (old && !old->branch && (!RawKeys || !old->path.empty()) &&
            index == old->path.front() && survivor == split)
            return bytes(ref);
        return prefix<RawKeys>(s, bytes{index}, bytes(survivor));
    }
    body += nil;
    return link(s, list(body));
}
template <bool RawKeys>
bytes find_value(Store &s, const Hash &root, View path, std::vector<bytes> *proof) {
    if (root == EMPTY_MPT_HASH)
        return {};
    View raw = s.get(root);
    bool first = true;
    for (;;) {
        // Embedded children are already contained in their parent's RLP.
        if (proof && (first || raw.size() >= 32))
            proof->emplace_back(raw);
        first = false;
        if (mpt::full_branch(raw)) {
            if (RawKeys && path.empty())
                return {};
            require(!path.empty() && path.front() < 16, "unexpected branch");
            raw = s.get(fixed<Hash>(raw.substr(4 + 33 * path.front(), 32)));
            path.remove_prefix(1);
            continue;
        }
        mpt::ParsedNode<RawKeys, false> node(raw);
        if (node.branch) {
            if (RawKeys && path.empty())
                return bytes(take(node.tail).payload);
            require(!path.empty() && path.front() < 16, "unexpected branch");
            auto ref = node.children[path.front()];
            path.remove_prefix(1);
            if (ref == nil)
                return {};
            raw = resolve(s, ref);
        } else {
            if (path.size() < node.path || (node.leaf && path.size() != node.path))
                return {};
            // The validated compact string ends immediately before the second
            // RLP item. ParsedNode bounds it to 33 bytes, including its flag.
            const auto size = 1 + node.path / 2;
            const auto packed = raw.substr(raw.size() - node.tail.size() - size, size);
            uint8_t expanded[66];
            for (size_t i = 0; i < packed.size(); ++i) {
                expanded[2 * i] = packed[i] >> 4;
                expanded[2 * i + 1] = packed[i] & 15;
            }
            if (!path.starts_with(View{expanded + (2 - (node.path & 1)), node.path}))
                return {};
            path.remove_prefix(node.path);
            if (node.leaf)
                return bytes(take(node.tail).payload);
            raw = resolve(s, node.tail);
        }
    }
}
template <bool RawKeys>
Hash apply_edits(Store &s, const Hash &root, std::vector<Edit> &entries, unsigned jobs) {
    if (entries.empty())
        return root;
    std::sort(entries.begin(), entries.end(), [](auto &a, auto &b) { return a.path < b.path; });
    for (size_t i = 1; i < entries.size(); ++i)
        require(entries[i - 1].path != entries[i].path, "duplicate key");
    if (!RawKeys && jobs > 1 && s.witness_only && !s.base && !s.load && entries.size() >= 256 &&
        root != EMPTY_MPT_HASH && mpt::full_branch(s.get(root))) {
        // Leave small batches serial. Worker startup and the final merge
        // dominate at low edit counts. Only a complete witness in memory
        // allows concurrent lookups without a database callback.
        // First-level children of a full branch are independent. The input
        // store is immutable until all readers have finished. All output stays
        // private to its worker until the partition is complete.
        const TrieNode old(s.get(root));
        std::array<size_t, 17> offsets{};
        for (auto &entry : entries) {
            require(!entry.path.empty() && entry.path.front() < 16, "unexpected branch");
            ++offsets[entry.path.front() + 1];
        }
        for (size_t i = 1; i < offsets.size(); ++i)
            offsets[i] += offsets[i - 1];
        std::array<bytes, 16> branches;
        std::array<Store, 16> output;
        parallel_for(16, jobs, [&](size_t i) {
            output[i].base = &s;
            auto edits =
                std::span<const Edit>{entries}.subspan(offsets[i], offsets[i + 1] - offsets[i]);
            branches[i] = change<false>(output[i], old.children[i], edits, 1);
        });
        unsigned count = 0;
        bytes body;
        body.reserve(529);
        for (auto &branch : branches) {
            count += branch != nil;
            body += branch;
        }
        if (count >= 2) {
            for (auto &sub : output)
                s.writes.merge(sub.writes);
            body += nil;
            return s.save(list(body));
        }
        // Deleting all or all but one branch needs canonical path collapse.
    }
    auto ref = change<RawKeys>(s, root == EMPTY_MPT_HASH ? nil : rlp::encode(root), entries, 0);
    if (ref == nil)
        return EMPTY_MPT_HASH;
    if (ref.size() < 32)
        return s.save(std::move(ref));
    return fixed<Hash>(View(ref).substr(1));
}
void check_raw_path(View path) {
    require(path.size() <= 64 && std::all_of(path.begin(), path.end(), [](auto n) { return n < 16; }),
            "invalid raw trie path");
}
// A bound is the still-unmatched suffix of the search key. Once we diverge
// on the requested side, take the first (or last) key of that subtree.
bool seek_raw(Store &s, View ref, std::optional<View> bound, bool forward, bytes &key) {
    if (!forward && bound && bound->empty())
        return false; // No descendant precedes its own prefix. No witness needed.
    mpt::ParsedNode<true> node(resolve(s, ref));
    if (!node.branch) {
        require(key.size() + node.path.size() <= 64, "raw trie path too long");
        if (bound) {
            if (bound->starts_with(node.path))
                bound->remove_prefix(node.path.size());
            else {
                if ((View(node.path) > *bound) != forward)
                    return false;
                bound.reset();
            }
        }
        key += node.path;
        if (node.leaf)
            return !bound || (!forward && !bound->empty());
        return seek_raw(s, node.tail, bound, forward, key);
    }

    // A branch's value sorts before all its children. Only the matching
    // edge may need backtracking, and no other sibling needs a bound.
    if (forward && !bound && node.tail != nil)
        return true;
    const bool follow = bound && !bound->empty();
    const int first = follow ? bound->front() : (forward ? 0 : 15);
    const size_t depth = key.size();
    for (int i = first; i >= 0 && i < 16; i += forward ? 1 : -1) {
        auto child = node.children[i];
        if (child == nil)
            continue;
        require(depth < 64, "raw trie path too long");
        key.push_back(uint8_t(i));
        std::optional<View> suffix;
        if (follow && i == first)
            suffix = bound->substr(1);
        if (seek_raw(s, child, suffix, forward, key))
            return true;
        key.resize(depth);
    }
    return !forward && node.tail != nil;
}
std::optional<bytes> neighbor_raw(Store &s, const Hash &root, View path, bool forward) {
    check_raw_path(path);
    bytes key;
    if (root == EMPTY_MPT_HASH || !seek_raw(s, rlp::encode(root), path, forward, key))
        return std::nullopt;
    return key;
}
} // namespace
bytes lookup(Store &s, const Hash &root, View path, std::vector<bytes> *proof) {
    return find_value<false>(s, root, path, proof);
}
bytes lookup_raw(Store &s, const Hash &root, View path, std::vector<bytes> *proof) {
    check_raw_path(path);
    return find_value<true>(s, root, path, proof);
}
std::optional<bytes> previous_raw(Store &s, const Hash &root, View path) {
    return neighbor_raw(s, root, path, false);
}
std::optional<bytes> next_raw(Store &s, const Hash &root, View path) {
    return neighbor_raw(s, root, path, true);
}
Hash update(Store &s, const Hash &root, std::vector<Edit> &entries, unsigned jobs) {
    return apply_edits<false>(s, root, entries, jobs);
}
Hash update_raw(Store &s, const Hash &root, std::vector<Edit> &entries) {
    for (const auto &entry : entries)
        check_raw_path(entry.path);
    return apply_edits<true>(s, root, entries, 1);
}
namespace {
// A fresh ordered trie is never queried. Reduce each completed subtree to
// its parent reference immediately instead of retaining all nodes in a Store.
struct Leaf {
    View value;
    // An integer key uses at most one RLP length byte and sizeof(size_t)
    // big-endian value bytes. Each byte becomes two trie nibbles.
    uint8_t path[2 * (1 + sizeof(size_t))];
    uint8_t length;

    Leaf(size_t i, View v) : value(v) {
        if (i < 128) {
            const uint8_t key = i ? uint8_t(i) : 0x80;
            path[0] = key >> 4;
            path[1] = key & 15;
            length = 2;
            return;
        }
        const auto size = (std::bit_width(i) + 7) / 8;
        path[0] = 8;
        path[1] = uint8_t(size);
        length = uint8_t(2 * (1 + size));
        for (auto n = length; n > 2; i >>= 4)
            path[--n] = uint8_t(i & 15);
    }
    View suffix(size_t depth) const { return View{path, length}.substr(depth); }
};
// The parent consumes each child before descending again, so one encoding
// buffer can serve the whole list, even across different branches.
void ordered_node(std::span<const Leaf> leaves, size_t depth, bytes &node) {
    auto lo = leaves.front().suffix(depth);
    if (leaves.size() == 1)
        return encode_leaf(lo, leaves.front().value, node);

    bytes body;
    auto child = [&](std::span<const Leaf> group, size_t n) {
        ordered_node(group, depth + n, node);
        if (node.size() < 32) {
            body += node;
        } else {
            body.push_back(0xa0); // RLP string of 32 bytes
            body.append(digest(node).bytes, 32);
        }
    };
    auto finish = [&] {
        node.clear();
        node += rlp::internal::encode_length<0xc0>(body.size());
        node += body;
    };
    auto hi = leaves.back().suffix(depth);
    size_t common = 0;
    while (common < lo.size() && common < hi.size() && lo[common] == hi[common])
        ++common;
    if (common) {
        body = compact(lo.substr(0, common), false);
        child(leaves, common);
        return finish();
    }
    body.reserve(529);
    size_t slot = 0;
    // RLP-encoded integers are prefix-free, so every leaf has a next nibble here.
    while (!leaves.empty()) {
        auto digit = leaves.front().path[depth];
        size_t count = 1;
        while (count < leaves.size() && leaves[count].path[depth] == digit)
            ++count;
        body.append(digit - slot, 0x80);
        child(leaves.first(count), 1);
        slot = digit + 1;
        leaves = leaves.subspan(count);
    }
    body.append(17 - slot, 0x80);
    finish();
}
} // namespace
Hash ordered_root(const std::vector<bytes> &values) {
    if (values.empty())
        return EMPTY_MPT_HASH;
    if (values.size() == 1) {
        constexpr uint8_t key[]{8, 0};
        return values[0].empty() ? EMPTY_MPT_HASH : digest(encode_leaf(View{key, 2}, values[0]));
    }
    std::vector<Leaf> leaves;
    leaves.reserve(values.size());
    auto append = [&](size_t i) {
        if (!values[i].empty())
            leaves.emplace_back(i, values[i]);
    };
    // RLP(0) is 0x80. Its lexical position is after 1..127 and before 128.
    for (size_t i = 1; i < values.size() && i < 128; ++i)
        append(i);
    append(0);
    for (size_t i = 128; i < values.size(); ++i)
        append(i);
    if (leaves.empty())
        return EMPTY_MPT_HASH;
    bytes node;
    ordered_node(leaves, 0, node);
    return digest(node);
}
} // namespace eth
