#pragma once
#include "peer.hpp"
#include <filesystem>
#include <span>

namespace eth {
struct SnapshotUnavailable : Invalid {
    SnapshotUnavailable() : Invalid("snapshot pivot unavailable") {}
};
struct SnapshotDownload {
    std::vector<bytes> access_lists;
    // Remove the attempted and fallback caches only after atomic installation.
    std::vector<std::filesystem::path> directories;
};
// Lazily open one additional session meeting the requested Snap version.
// No more candidates are available when the factory returns nullptr.
using NextSnapPeer = std::function<std::unique_ptr<wire::Peer>(unsigned min_version)>;
// The callback persists verified, content-addressed trie objects, never chain
// pointers. Return the verified suffix of access lists for atomic publication
// with path.back(), or an empty vector for a direct range download.
SnapshotDownload fetch_snapshot(wire::Peer &, std::span<const Header> path, std::filesystem::path,
                                std::stop_token, const std::function<bytes(const Hash &)> &load,
                                const std::function<void(const Store &)> &persist,
                                const NextSnapPeer &next_peer);
} // namespace eth
