#pragma once
#include "peer.hpp"
#include <filesystem>
#include <span>

namespace eth {
struct SnapshotUnavailable : Invalid {
    SnapshotUnavailable() : Invalid("snapshot pivot unavailable") {}
};
// The callback persists verified, content-addressed trie objects, never chain
// pointers. Return the verified suffix of access lists for atomic publication
// with path.back(), or an empty vector for a direct range download.
std::vector<bytes> fetch_snapshot(wire::Peer &, std::span<const Header> path, std::filesystem::path,
                                  std::stop_token, const std::function<bytes(const Hash &)> &load,
                                  const std::function<void(const Store &)> &persist);
} // namespace eth
