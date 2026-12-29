#pragma once
#include "peer.hpp"
#include <filesystem>

namespace eth {
// The callback persists verified, content-addressed trie objects, never chain
// pointers. Only the caller can publish the pivot after all ranges complete.
void fetch_snapshot(wire::Peer &, const Hash &, std::filesystem::path, std::stop_token,
                    const std::function<void(const Store &)> &persist);
} // namespace eth
