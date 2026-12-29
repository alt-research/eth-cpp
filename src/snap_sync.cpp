#include "snap_sync.hpp"
#include "trie_node.hpp"
#include <fstream>

namespace eth {
namespace {
namespace fs = std::filesystem;
constexpr uint64_t page_bytes = 256 << 10;
Hash highest() {
    Hash h;
    std::fill_n(h.bytes, 32, 0xff);
    return h;
}
Hash successor(Hash h) {
    for (int i = 31; i >= 0; --i)
        if (++h.bytes[i] != 0)
            return h;
    throw Invalid("snapshot key overflow");
}
Hash slim_hash(View &fields, const Hash &empty) {
    auto item = take(fields);
    require(!item.is_list, "expected slim account hash");
    return item.payload.empty() ? empty : fixed<Hash>(item.payload);
}

// Check the two boundary paths against the header commitment. A subtree fully
// inside the interval is reconstructed from the supplied leaves. Comparing
// its reference detects omissions, duplicates and invented interior data even
// when the first and last leaves have perfectly good proofs.
class RangeVerifier {
    Store proof;
    Store &objects;
    const std::vector<Edit> &entries;
    bytes lower, upper;
    size_t pos = 0;
    bool more = false;

    void subtree(View ref, const bytes &path) {
        if (ref == mpt::nil)
            return;
        const View prefix{path};
        require(prefix.size() <= 64, "overlong trie path");
        auto left = View(lower).substr(0, prefix.size());
        auto right = View(upper).substr(0, prefix.size());
        if (prefix < left)
            return;
        if (prefix > right) {
            more = true;
            return;
        }
        if (prefix > left && prefix < right) {
            std::vector<Edit> batch;
            while (pos < entries.size() && View(entries[pos].path).starts_with(prefix)) {
                auto &entry = entries[pos++];
                batch.push_back({entry.path.substr(prefix.size()), entry.value});
            }
            require(!batch.empty(), "missing snapshot subtree");
            auto hash = update(objects, EMPTY_MPT_HASH, batch);
            auto &raw = objects.get(hash);
            require(raw.size() < 32 ? ref == raw : ref == rlp::encode(hash),
                    "snapshot subtree mismatch");
            return;
        }
        auto raw = mpt::resolve(proof, ref);
        if (raw.size() >= 32 || path.empty())
            objects.save(bytes(raw));
        mpt::TrieNode node(raw);
        if (node.branch) {
            require(path.size() < 64, "bad branch depth");
            for (uint8_t i = 0; i < 16; ++i)
                subtree(node.children[i], path + i);
        } else if (!node.leaf) {
            subtree(node.tail, path + node.path);
        } else {
            auto key = path + node.path;
            require(key.size() == 64, "bad snapshot leaf depth");
            if (key > upper)
                more = true;
            else if (key >= lower) {
                require(pos < entries.size() && entries[pos].path == key &&
                            entries[pos].value == take(node.tail).payload,
                        "wrong snapshot boundary");
                ++pos;
            }
        }
    }

  public:
    RangeVerifier(Store &out, const std::vector<Edit> &leaves, const Hash &start)
        : objects(out), entries(leaves), lower(path_of(start)), upper(leaves.back().path) {}
    bool check(const Hash &root, View nodes) try {
        size_t count = 0;
        while (!nodes.empty()) {
            auto item = take(nodes);
            require(!item.is_list && item.payload.size() <= 1024 && ++count <= 132,
                    "invalid range proof");
            proof.save(bytes(item.payload));
        }
        subtree(rlp::encode(root), {});
        require(pos == entries.size(), "extra snapshot entries");
        return more;
    } catch (const Missing &) {
        throw Invalid("incomplete range proof");
    }
};

struct Page {
    std::vector<Edit> leaves;
    std::vector<std::pair<Hash, Hash>> storage;
    std::vector<Hash> codes;
    Hash last{};
    bool read(Store &objects, const Hash &root, const Hash &start, bool accounts, View rows,
              View proof) {
        while (!rows.empty()) {
            auto fields = sublist(rows);
            Hash key;
            require(rlp::decode(fields, key) && key >= start && (leaves.empty() || key > last),
                    "unordered snapshot range");
            last = key;
            auto value = take(fields);
            require(fields.empty(), "extra snapshot leaf fields");
            if (accounts) {
                auto slim = value.is_list ? value.payload : single_list(value.payload);
                uint64_t nonce;
                uint256 balance;
                require(rlp::decode_multi(slim, nonce, balance), "invalid slim account");
                auto slots = slim_hash(slim, EMPTY_MPT_HASH);
                auto code = slim_hash(slim, evmone::state::Account::EMPTY_CODE_HASH);
                require(slim.empty(), "extra account fields");
                if (slots != EMPTY_MPT_HASH)
                    storage.emplace_back(key, slots);
                if (code != evmone::state::Account::EMPTY_CODE_HASH)
                    codes.push_back(code);
                leaves.push_back({path_of(key), rlp::encode_tuple(nonce, balance, slots, code)});
            } else {
                uint256 number;
                auto raw = value.payload;
                require(!value.is_list && rlp::decode(raw, number) && raw.empty() && number != 0,
                        "bad snapshot storage slot");
                leaves.push_back({path_of(key), bytes(value.payload)});
            }
        }
        require(!leaves.empty(), "no progress downloading state");
        if (proof.empty()) {
            require(start == Hash{} && update(objects, EMPTY_MPT_HASH, leaves) == root,
                    "unproven partial snapshot");
            return false;
        }
        return RangeVerifier(objects, leaves, start).check(root, proof);
    }
};

class DownloadState {
    wire::Peer &peer;
    const Hash &root;
    fs::path directory;
    std::stop_token stop;
    const std::function<void(const Store &)> &persist;
    Store objects;
    void check() {
        if (stop.stop_requested())
            throw Missing("snapshot download interrupted");
    }
    // Cache only verified responses. On restart replay their proofs against
    // this exact root and origin, including all code/storage dependencies.
    template <class Verify> void request(uint8_t code, const bytes &fields, Verify verify) {
        check();
        auto file = directory / (std::to_string(code) + "-" + hex_data(digest(fields)));
        if (fs::exists(file)) {
            auto size = fs::file_size(file);
            if (size <= wire::max_message) {
                std::ifstream in(file, std::ios::binary);
                bytes data(size, 0);
                if (in.read(reinterpret_cast<char *>(data.data()), size)) {
                    try {
                        verify(data);
                        return;
                    } catch (const Invalid &) {
                        fs::remove(file);
                        throw;
                    }
                }
            }
            fs::remove(file);
        }
        auto reply = peer.snap_query(code, fields);
        verify(reply);
        auto part = file.string() + ".part";
        std::ofstream out(part, std::ios::binary | std::ios::trunc);
        out.exceptions(std::ios::badbit | std::ios::failbit);
        out.write(reinterpret_cast<const char *>(reply.data()), reply.size());
        out.close();
        fs::rename(part, file);
    }
    void flush() {
        if (objects.writes.empty())
            return;
        persist(objects);
        objects = {};
    }
    void programs(std::vector<Hash> &codes) {
        std::sort(codes.begin(), codes.end());
        codes.erase(std::unique(codes.begin(), codes.end()), codes.end());
        for (size_t offset = 0; offset < codes.size();) {
            bytes hashes;
            const auto end = std::min(offset + 256, codes.size());
            for (size_t i = offset; i < end; ++i)
                hashes += rlp::encode(codes[i]);
            request(4, list(hashes) + rlp::encode(uint64_t{2 << 20}), [&](View fields) {
                auto rows = single_list(fields);
                require(!rows.empty(), "missing snapshot bytecode");
                while (!rows.empty()) {
                    auto item = take(rows);
                    require(offset < end && !item.is_list && !item.payload.empty() &&
                                objects.save_code(bytes(item.payload)) == codes[offset],
                            "wrong snapshot bytecode");
                    ++offset;
                }
            });
        }
    }
    // Request many small storage tries together. SNAP permits a proof
    // only on the last range. Continue a split trie on its own next time.
    void storage(const std::vector<std::pair<Hash, Hash>> &accounts) {
        Hash start{};
        for (size_t i = 0; i < accounts.size();) {
            auto end = std::min(accounts.size(), i + (start == Hash{} ? 128 : 1));
            bytes hashes;
            for (size_t j = i; j < end; ++j)
                hashes += rlp::encode(accounts[j].first);
            auto fields = rlp::encode(root) + list(hashes) + rlp::encode(start) +
                          rlp::encode(highest()) + rlp::encode(page_bytes);
            request(2, fields, [&](View payload) {
                auto ranges = sublist(payload);
                auto proof = sublist(payload);
                require(payload.empty() && !ranges.empty(), "missing storage ranges");
                while (!ranges.empty()) {
                    require(i < end, "unexpected storage range");
                    auto rows = sublist(ranges);
                    Page part;
                    auto more = part.read(objects, accounts[i].second, start, false, rows,
                                          ranges.empty() ? proof : View{});
                    if (more)
                        start = successor(part.last);
                    else {
                        start = {};
                        ++i;
                    }
                }
            });
            if (objects.writes.size() >= 16384)
                flush();
        }
    }
    void accounts() {
        Hash start{};
        bool more;
        // Start with small checkpoints on a new peer. Grow the range as
        // soon as the first MiB of state has passed proof verification.
        size_t verified = 0;
        do {
            const uint64_t budget = verified < (1 << 20) ? (32 << 10) : page_bytes;
            auto fields = rlp::encode(root) + rlp::encode(start) + rlp::encode(highest()) +
                          rlp::encode(budget);
            Page page;
            request(0, fields, [&](View response) {
                auto rows = sublist(response);
                auto proof = sublist(response);
                require(response.empty(), "unexpected account range fields");
                more = page.read(objects, root, start, true, rows, proof);
                verified += rows.size();
            });
            programs(page.codes);
            storage(page.storage);
            if (objects.writes.size() >= 16384)
                flush();
            if (more)
                start = successor(page.last);
        } while (more);
    }

  public:
    DownloadState(wire::Peer &peer, const Hash &root, fs::path dir, std::stop_token stop,
                  const std::function<void(const Store &)> &save)
        : peer(peer), root(root), directory(std::move(dir)), stop(stop), persist(save) {}
    void run() {
        require(peer.snapshot == 1, "snap/1 unavailable");
        fs::create_directories(directory);
        if (root != EMPTY_MPT_HASH)
            accounts();
        flush();
    }
};
} // namespace

void fetch_snapshot(wire::Peer &peer, const Hash &root, fs::path directory, std::stop_token stop,
                    const std::function<void(const Store &)> &persist) {
    DownloadState(peer, root, std::move(directory), stop, persist).run();
}
} // namespace eth
