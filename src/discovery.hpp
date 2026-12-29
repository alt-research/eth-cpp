#pragma once
#include "peer.hpp"

namespace eth::wire {
// The Go transport validates signed ENRs and binds only 127.0.0.1/udp.
// This IPC channel exchanges local dial candidates, never chain data.
class Discovery {
    Transport transport;
    std::mutex ipc;
    std::string path, fork;
    Json exchange(uint8_t code, const std::string &value);

  public:
    Json identity;
    struct Seed {
        std::string url, record;
    };
    std::vector<Seed> saved;
    Discovery(const std::string &binary, View key, const std::string &data, const Json &settings);
    void update_fork(View id);
    std::pair<std::string, std::optional<uint64_t>> resolve(const std::string &name);
    void remember(const std::string &url, const std::string &name);
    Json candidates() { return exchange(3, "[]"); }
};
} // namespace eth::wire
