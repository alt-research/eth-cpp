#pragma once
#include "node.hpp"
#include <array>
#include <fcntl.h>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <csignal>
#include <fstream>
#include <iostream>
#include <poll.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>
#include <zlib.h>

extern char **environ;
namespace eth::wire {
using Clock = std::chrono::steady_clock;
constexpr size_t max_message = 10 << 20;
constexpr auto timeout = std::chrono::seconds(20);

// A separate, replaceable RLPx transport handles key management, Snappy,
// encryption and the base protocol. It has no access to the database API.
class Transport {
    int fd = -1;
    pid_t pid = -1;

    void transfer(uint8_t *data, size_t size, bool sending, Clock::time_point until) {
        while (size) {
            auto left = std::chrono::duration_cast<std::chrono::milliseconds>(until - Clock::now());
            pollfd p{fd, short(sending ? POLLOUT : POLLIN), 0};
            require(left.count() > 0, "peer deadline");
            auto ready = poll(&p, 1, int(left.count()));
            if (ready < 0 && errno == EINTR)
                continue;
            require(ready > 0, "peer timeout");
            auto n = sending ? write(fd, data, size) : read(fd, data, size);
            if (n < 0 && errno == EINTR)
                continue;
            require(n > 0, "peer closed");
            size -= n;
            data += n;
        }
    }

  public:
    Transport(const std::string &binary, const std::string &node, int accepted = -1) {
        // In concurrent downloads no transport may inherit another session's pipes.
        static std::mutex spawn_lock;
        std::lock_guard lock(spawn_lock);
        int sockets[2];
        require(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0, "socketpair");
        if (fcntl(sockets[0], F_SETFD, FD_CLOEXEC) == -1 ||
            fcntl(sockets[1], F_SETFD, FD_CLOEXEC) == -1) {
            close(sockets[0]);
            close(sockets[1]);
            throw Missing("setting close-on-exec");
        }
        posix_spawn_file_actions_t actions;
        auto e = posix_spawn_file_actions_init(&actions);
        if (!e) {
            char *args[]{const_cast<char *>(binary.c_str()), const_cast<char *>(node.c_str()), nullptr};
            e = posix_spawn_file_actions_addclose(&actions, sockets[0]) ||
                posix_spawn_file_actions_adddup2(&actions, sockets[1], STDIN_FILENO) ||
                posix_spawn_file_actions_adddup2(&actions, sockets[1], STDOUT_FILENO) ||
                posix_spawn_file_actions_addclose(&actions, sockets[1]) ||
                (accepted >= 0 && posix_spawn_file_actions_adddup2(&actions, accepted, 3)) ||
                posix_spawn(&pid, binary.c_str(), &actions, nullptr, args, environ);
            posix_spawn_file_actions_destroy(&actions);
        }
        close(sockets[1]);
        if (e) {
            close(sockets[0]);
            throw Missing("cannot start RLPx transport " + binary);
        }
        fd = sockets[0];
    }
    Transport(const Transport &) = delete;
    ~Transport() {
        close(fd);
        kill(pid, SIGTERM);
        while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {
        }
    }
    void send(uint8_t code, bytes data) {
        auto until = Clock::now() + timeout;
        uint8_t frame[5]{code};
        intx::be::unsafe::store(frame + 1, uint32_t(data.size()));
        transfer(frame, 5, true, until);
        transfer(data.data(), data.size(), true, until);
    }
    bool ready(int millis) {
        pollfd p{fd, POLLIN, 0};
        auto n = poll(&p, 1, millis);
        if (n < 0 && errno == EINTR)
            return false;
        require(n >= 0, "peer poll failed");
        return n > 0;
    }
    std::pair<uint8_t, bytes> read_packet(Clock::time_point until) {
        uint8_t frame[5];
        transfer(frame, 5, false, until);
        auto length = intx::be::unsafe::load<uint32_t>(frame + 1);
        require(length > 0 && length <= max_message, "oversized eth packet");
        bytes data(length, 0);
        transfer(data.data(), length, false, until);
        return {frame[0], std::move(data)};
    }
    bytes receive(uint8_t expected) {
        auto until = Clock::now() + timeout;
        for (int packets = 0; packets < 256; ++packets) {
            auto [code, data] = read_packet(until);
            if (code == expected)
                return data;
            require(expected != 0, "expected status first");
            switch (code) {
            case 2:
            case 8:
            case 17: // Transaction and block range announcements.
                break;
            case 3:
            case 5:
            case 9:
            case 15: {
                // A downloader doesn't serve data. Send a well-formed empty reply.
                auto v = single_list(data);
                uint64_t id;
                require(rlp::decode(v, id), "malformed remote request");
                send(code + 1, list(rlp::encode(id) + list({})));
                break;
            }
            default:
                throw Invalid("unexpected eth message");
            }
        }
        throw Invalid("peer flooded unsolicited messages");
    }
};

struct Peer {
    Transport transport;
    uint64_t request = 0;
    Peer(const std::string &binary, const std::string &url, const Header &genesis, uint64_t network,
         const Header *tip = nullptr, int accepted = -1, View key = {}, const PeerForks &forks = {})
        : transport(binary, url, accepted) {
        if (accepted >= 0)
            transport.send(255, bytes{key});
        // Offline Orbit fetches have a genesis-active fork schedule.
        auto fork = forks.current;
        if (fork.empty()) {
            bytes sum(4, 0);
            intx::be::unsafe::store(sum.data(), uint32_t(crc32(0, genesis.hash.bytes, 32)));
            fork = rlp::encode_tuple(sum, uint64_t{0});
        }
        auto status = rlp::encode(uint64_t{69}) + rlp::encode(network) + rlp::encode(genesis.hash) +
                      fork + rlp::encode(uint64_t{0}) + rlp::encode(uint64_t(tip ? tip->number : 0)) +
                      rlp::encode(tip ? tip->hash : genesis.hash);
        transport.send(0, list(status));
        auto raw = transport.receive(0);
        auto body = single_list(raw);
        uint64_t version, id, first, last;
        Hash chain{}, head{};
        require(rlp::decode_multi(body, version, id, chain) && version == 69 && id == network &&
                    chain == genesis.hash,
                "incompatible peer chain or fork");
        auto remote = take(body).raw;
        require(remote == View(fork) || std::any_of(forks.compatible.begin(), forks.compatible.end(),
                                                    [&](const auto &f) { return remote == View(f); }),
                "incompatible peer fork ID");
        require(rlp::decode_multi(body, first, last, head) && body.empty() && first <= last &&
                    head != Hash{},
                "invalid peer range");
        std::cerr << "eth/69 peer " << url.substr(0, 20) << "... range " << first << "-" << last
                  << "\n";
    }
    bytes query(uint8_t code, bytes request_body) {
        transport.send(code, list(rlp::encode(++request) + request_body));
        auto raw = transport.receive(code + 1);
        auto body = single_list(raw);
        uint64_t reply;
        require(rlp::decode(body, reply) && reply == request, "wrong eth request ID");
        auto items = single_list(body);
        require(!items.empty(), "peer lacks requested data");
        return bytes{items};
    }
};

inline std::vector<std::string> peer_list(const std::string &file) {
    std::vector<std::string> peers;
    if (file.empty())
        return peers;
    std::ifstream in(file);
    std::string url;
    while (in >> url) {
        require((url.starts_with("enode://") || url.starts_with("enr:")) && url.size() <= 1024,
                "need one TCP enode or ENR per line");
        require(peers.size() < 4096, "peer list too large");
        if (std::find(peers.begin(), peers.end(), url) == peers.end())
            peers.push_back(url);
    }
    require(!peers.empty(), "no enodes in peers file");
    return peers;
}
} // namespace eth::wire
