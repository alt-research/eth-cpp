#include "frame.hpp"
#ifndef ETHCPP_BOGOTA

namespace eth {
namespace {
// The leanSPHINCS:160-v1 parameters frozen for Hegota devnet 1. All digests
// below are Keccak-256 truncated to 20 bytes. Each invocation includes the
// public seed and the complete 22-byte compressed address (SLH-DSA ADRSc).
constexpr size_t n = 20;
constexpr uint8_t chain = 0, wots = 1, tree = 2, fors = 3, roots = 4, digits = 7;
using Node = std::array<uint8_t, n>;
View view(const Node &node) {
    return {node.data(), n};
}
void put32(uint8_t *out, uint32_t word) {
    for (size_t i = 0; i < 4; ++i)
        out[i] = uint8_t(word >> (24 - 8 * i));
}
struct Verifier {
    View signature;
    std::array<uint8_t, n + 22 + 40 * n> buffer;
    View read(size_t len) {
        auto part = signature.substr(0, len);
        signature.remove_prefix(len);
        return part;
    }
    void address(uint8_t layer, uint32_t subtree, uint32_t leaf) {
        buffer[n] = layer;
        // Subtree indices have at most 25 bits. The upper four bytes stay zero.
        put32(&buffer[n + 5], subtree);
        put32(&buffer[n + 10], leaf);
    }
    Node hash(uint8_t kind, uint32_t first, uint32_t second, View left, View right = {}) {
        buffer[n + 9] = kind;
        put32(&buffer[n + 14], first);
        put32(&buffer[n + 18], second);
        auto end = std::copy(left.begin(), left.end(), buffer.begin() + n + 22);
        end = std::copy(right.begin(), right.end(), end);
        const auto full = digest({buffer.data(), size_t(end - buffer.begin())});
        Node result;
        std::copy_n(full.bytes, n, result.begin());
        return result;
    }
    Node climb(uint8_t kind, Node node, uint32_t leaf, unsigned height) {
        for (unsigned i = 1; i <= height; ++i) {
            auto sibling = read(n);
            node = leaf & 1 ? hash(kind, i, leaf >> 1, sibling, view(node))
                            : hash(kind, i, leaf >> 1, view(node), sibling);
            leaf >>= 1;
        }
        return node;
    }

    Node forest(View message) {
        // The first 170 digest bits select 17 leaves, 10 bits per tree.
        std::array<uint8_t, 17 * n> tops;
        for (unsigned i = 0; i < 17; ++i) {
            const auto pos = i * 10;
            const auto pair = (message[pos / 8] << 8) | message[pos / 8 + 1];
            const auto leaf = (i << 10) | ((pair >> (6 - pos % 8)) & 1023);
            auto node = hash(fors, 0, leaf, read(n));
            node = climb(fors, node, leaf, 10);
            std::copy(node.begin(), node.end(), tops.begin() + n * i);
        }
        return hash(roots, 0, 0, {tops.data(), tops.size()});
    }

    bool layer(Node &node, unsigned level, uint32_t leaf, uint32_t subtree, unsigned height) {
        address(uint8_t(level), subtree, leaf);
        const auto digest = hash(digits, 0, 0, view(node), read(4));
        unsigned sum = 0;
        std::array<uint8_t, 40 * n> endpoints;
        for (unsigned i = 0; i < 40; ++i) {
            const unsigned digit = (i & 1) ? digest[i / 2] & 15 : digest[i / 2] >> 4;
            sum += digit;
            auto value = read(n);
            Node next;
            for (unsigned step = digit; step < 15; ++step) {
                next = hash(chain, i, step, value);
                value = view(next);
            }
            std::copy(value.begin(), value.end(), endpoints.begin() + n * i);
        }
        if (sum != 375)
            return false;
        node = hash(wots, 0, 0, {endpoints.data(), endpoints.size()});
        address(uint8_t(level), subtree, 0);
        node = climb(tree, node, leaf, height);
        return true;
    }
};
} // namespace

bool frame_sphincs(View key, View message, View signature) {
    // R, 17 FORS openings of height 10, three WOTS+C signatures and
    // authentication paths of heights 5, 5, and 20 respectively.
    constexpr size_t size = n + 17 * (1 + 10) * n + 3 * (4 + 40 * n) + (5 + 5 + 20) * n;
    static_assert(size == 6772);
    if (key.size() != 40 || message.size() != 40 || signature.size() != size)
        return false;
    Verifier verify{signature, {}};
    std::copy_n(key.begin(), n, verify.buffer.begin());
    constexpr std::string_view context{"\0\x12leanSPHINCS:160-v1", 20};
    bytes input{verify.read(n)};
    input += key;
    input.append(reinterpret_cast<const uint8_t *>(context.data()), context.size());
    input += message;
    auto hash = digest(input);
    const auto *h = hash.bytes;
    uint32_t index = ((uint32_t(h[22]) & 1) << 29) | (uint32_t(h[23]) << 21) | (uint32_t(h[24]) << 13) |
                     (uint32_t(h[25]) << 5) | (h[26] & 31);
    verify.address(0, index >> 5, index & 31);
    auto node = verify.forest({h, 32});
    unsigned level = 0;
    for (unsigned height : {5, 5, 20}) {
        const auto leaf = index & ((1u << height) - 1);
        index >>= height;
        if (!verify.layer(node, level++, leaf, index, height))
            return false;
    }
    return verify.signature.empty() && view(node) == key.substr(n);
}
} // namespace eth
#endif
