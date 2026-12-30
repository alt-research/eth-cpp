#include "frame.hpp"

namespace eth {
namespace {
// Both Hegota schedules truncate Keccak-256 to n bytes. Each invocation
// includes the public seed and 22-byte compressed address (SLH-DSA ADRSc).
constexpr uint8_t chain = 0, wots = 1, tree = 2, fors = 3, roots = 4, digits = 7;
void put32(uint8_t *out, uint32_t word) {
    for (size_t i = 0; i < 4; ++i)
        out[i] = uint8_t(word >> (24 - 8 * i));
}
template <size_t n> struct Verifier {
    static_assert(n == 18 || n == 20);
    static constexpr unsigned openings = n == 18 ? 16 : 17;
    static constexpr unsigned chains = 2 * n;
    static constexpr unsigned digit_sum = n == 18 ? 340 : 375;
    static constexpr unsigned top_height = n == 18 ? 18 : 20;
    using Node = std::array<uint8_t, n>;
    static View view(const Node &node) { return {node.data(), n}; }
    View signature;
    std::array<uint8_t, n + 22 + chains * n> buffer;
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
        // Each FORS tree takes ten bits from the start of the digest.
        std::array<uint8_t, openings * n> tops;
        for (unsigned i = 0; i < openings; ++i) {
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
        std::array<uint8_t, chains * n> endpoints;
        for (unsigned i = 0; i < chains; ++i) {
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
        if (sum != digit_sum)
            return false;
        node = hash(wots, 0, 0, {endpoints.data(), endpoints.size()});
        address(uint8_t(level), subtree, 0);
        node = climb(tree, node, leaf, height);
        return true;
    }
};

template <size_t n> bool verify_signature(View key, View message, View signature) {
    using V = Verifier<n>;
    // R, the FORS openings, then three WOTS+C signatures and their paths.
    constexpr size_t size =
        n + V::openings * 11 * n + 3 * (4 + V::chains * n) + (5 + 5 + V::top_height) * n;
    static_assert(size == (n == 18 ? 5646 : 6772));
    if (key.size() != 2 * n || message.size() != 2 * n || signature.size() != size)
        return false;
    V verify{signature, {}};
    std::copy_n(key.begin(), n, verify.buffer.begin());
    constexpr auto context =
        n == 18 ? std::string_view{"\0\x28leanSPHINCS:n18:h5.5.18:k16a10w16v36T340", 42}
                : std::string_view{"\0\x12leanSPHINCS:160-v1", 20};
    bytes input{verify.read(n)};
    input += key;
    input.append(reinterpret_cast<const uint8_t *>(context.data()), context.size());
    input += message;
    auto hash = digest(input);
    const auto *h = hash.bytes;
    // The subtree and leaf each start on a byte boundary after the FORS bits.
    constexpr unsigned start = (10 * V::openings + 7) / 8;
    constexpr unsigned bits = 5 + V::top_height;
    constexpr unsigned end = start + (bits + 7) / 8;
    uint32_t subtree = 0;
    for (unsigned i = start; i < end; ++i)
        subtree = (subtree << 8) | h[i];
    subtree &= (1u << bits) - 1;
    uint32_t index = (subtree << 5) | (h[end] & 31);
    verify.address(0, index >> 5, index & 31);
    auto node = verify.forest({h, 32});
    unsigned level = 0;
    for (unsigned height : {5u, 5u, V::top_height}) {
        const auto leaf = index & ((1u << height) - 1);
        index >>= height;
        if (!verify.layer(node, level++, leaf, index, height))
            return false;
    }
    return verify.signature.empty() && V::view(node) == key.substr(n);
}
} // namespace

bool frame_sphincs(View key, View message, View signature) {
    return verify_signature<20>(key, message, signature);
}

bool frame_sphincs_devnet0(View key_hash, View message, View proof) {
    // Devnet 0 carries the public key in the proof and commits to it in
    // the claim. Its 32-byte message is right-padded to 36 bytes.
    if (key_hash.size() != 32 || message.size() != 32 || proof.size() != 36 + 5646)
        return false;
    const auto key = proof.substr(0, 36);
    const auto commitment = digest(key);
    if (key_hash != View{commitment.bytes, 32})
        return false;
    std::array<uint8_t, 36> padded{};
    std::copy(message.begin(), message.end(), padded.begin());
    return verify_signature<18>(key, {padded.data(), padded.size()}, proof.substr(36));
}
} // namespace eth
