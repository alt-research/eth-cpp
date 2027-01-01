#pragma once
#include "node.hpp"
#include <algorithm>
#include <array>
#include <fcntl.h>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cinttypes>
#include <csignal>
#include <cstdio>
#include <fstream>
#include <future>
#include <iostream>
#include <poll.h>
#include <spawn.h>
#ifdef __linux__
#include <sys/eventfd.h>
#endif
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>
#include <zlib.h>

extern char **environ;
namespace eth::wire {
using Clock = std::chrono::steady_clock;
constexpr size_t max_message = 10 << 20;
// Local IPC codes. The transport maps SNAP to the wire offset for the negotiated ETH version.
constexpr uint8_t snap_base = 0x20;
constexpr uint8_t interrupted = 252;
constexpr uint8_t negotiated = 254;
constexpr auto timeout = std::chrono::seconds(20);

struct Interrupted : Invalid {
    Interrupted() : Invalid("peer transport interrupted") {}
};

// ETH/69+ Status and BlockRangeUpdate carry the same availability
// announcement. The announced head never replaces a forkchoice target.
struct BlockRange {
    uint64_t first = 0, last = 0;
    Hash head{};
    static BlockRange decode(View fields) {
        BlockRange range;
        require(rlp::decode_multi(fields, range.first, range.last, range.head) && fields.empty() &&
                    range.first <= range.last && range.head != Hash{},
                "invalid peer range");
        return range;
    }
};

// Dedicated downloaders share one immutable block with no SQLite access.
struct SyncBlock {
    Header header;
    bytes body, receipts;
    std::optional<bytes> access_list;
    // Recent canonical headers, newest first. Genesis may be separated
    // from this window by a gap in the retained history.
    std::vector<std::pair<Hash, bytes>> recent;
    std::pair<Hash, bytes> genesis;
    bytes headers(View origin, uint64_t count, uint64_t skip, bool reverse) const;
};
bytes serve_sync_block(uint8_t code, unsigned version, uint64_t id, View fields,
                       const Header &advertised, const SyncBlock *block);
bytes sync_access_lists(View hashes, uint64_t limit, const Header &advertised, const SyncBlock *block);
bytes join_block_body(const Header &h, View &bodies);
using PoolReply = std::function<bytes(uint8_t, View, unsigned, bytes &)>;

// A separate, replaceable RLPx transport handles key management, Snappy,
// encryption and the base protocol. It has no access to the database API.
class Transport {
    friend struct Queries;
    inline static std::mutex spawn_lock;
    int fd = -1;
    pid_t pid = -1;
    Clock::time_point pool_window{};
    size_t pool_requests = 0, pool_received = 0, pool_served = 0;

    void transfer(uint8_t *data, size_t size, bool sending, Clock::time_point until,
                  std::span<uint8_t> payload = {}) {
        while (size) {
            auto left = std::chrono::duration_cast<std::chrono::milliseconds>(until - Clock::now());
            require(left.count() > 0, "peer deadline");
            // The local descriptor is nonblocking. A peer loop may have
            // just observed readability. Poll only when progress stalls.
            ssize_t n;
            if (!payload.empty()) {
                iovec frame[]{{data, size}, {payload.data(), payload.size()}};
                n = writev(fd, frame, 2);
            } else {
                n = sending ? write(fd, data, size) : read(fd, data, size);
            }
            if (n < 0 && errno == EINTR)
                continue;
            if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
                pollfd p{fd, short(sending ? POLLOUT : POLLIN), 0};
                auto ready = poll(&p, 1, int(left.count()));
                if (ready < 0 && errno == EINTR)
                    continue;
                require(ready > 0, "peer timeout");
                continue;
            }
            if (n <= 0 && sending) {
                // The helper may have reported a socket loss and exited
                // while we were checking the previous reply. Only its
                // complete, pending control frame permits a fresh dial.
                constexpr std::array<uint8_t, 6> loss{interrupted, 0, 0, 0, 1, 0};
                std::array<uint8_t, 6> pending{};
                if (recv(fd, pending.data(), pending.size(), MSG_PEEK | MSG_DONTWAIT) ==
                        std::ssize(pending) &&
                    pending == loss)
                    throw Interrupted{};
            }
            require(n > 0, "peer closed");
            // A short writev may end inside either part of the frame.
            auto done = size_t(n);
            if (!payload.empty() && done >= size) {
                done -= size;
                data = payload.data();
                size = payload.size();
                payload = {};
            }
            size -= done;
            data += done;
        }
    }

  public:
    PoolReply pool_reply;
    Transport(const std::string &binary, const std::string &node, int accepted = -1,
              unsigned max_snapshot = 2, bool local_node = false, unsigned max_eth = 72) {
        // In concurrent downloads no transport may inherit another session's pipes.
        std::lock_guard lock(spawn_lock);
        int sockets[2];
        require(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0, "socketpair");
        // Some systems default to 8 KiB per local socket, forcing over a
        // thousand poll/write turns for a single 10 MiB ETH reply. Give each
        // sender room for larger bursts. The OS may cap or reject this hint.
        constexpr int target = 256 << 10;
        for (int endpoint : sockets) {
            int current = 0;
            socklen_t len = sizeof(current);
            if (getsockopt(endpoint, SOL_SOCKET, SO_SNDBUF, &current, &len) == 0 && current < target)
                setsockopt(endpoint, SOL_SOCKET, SO_SNDBUF, &target, sizeof(target));
        }
        // A large write can block after POLLOUT if the remote stops reading.
        // Only the C++ end is nonblocking so transfers honor the deadline.
        if (fcntl(sockets[0], F_SETFL, O_NONBLOCK) == -1 ||
            fcntl(sockets[0], F_SETFD, FD_CLOEXEC) == -1 ||
            fcntl(sockets[1], F_SETFD, FD_CLOEXEC) == -1) {
            close(sockets[0]);
            close(sockets[1]);
            throw Missing("setting close-on-exec");
        }
        posix_spawn_file_actions_t actions;
        auto e = posix_spawn_file_actions_init(&actions);
        if (!e) {
            const char *mode = local_node ? "--mux-node" : "--mux";
            const char *limit = max_eth == 71 ? "--eth71" : nullptr;
            if (max_snapshot == 1) {
                // Both Snap/1 profiles already limit ETH to version 71.
                if (!local_node)
                    mode = "--mux-one";
                limit = local_node ? "--snap1" : nullptr;
            }
            char *args[]{const_cast<char *>(binary.c_str()), const_cast<char *>(node.c_str()),
                         const_cast<char *>(mode), const_cast<char *>(limit), nullptr};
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
    // Wake poll and nonblocking transfers. The peer thread retains ownership
    // of the descriptor and still reaps its own helper.
    void interrupt() noexcept { shutdown(fd, SHUT_RDWR); }
    ~Transport() {
        close(fd);
        if (pid < 0)
            return;
        kill(pid, SIGTERM);
        while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {
        }
    }
    void send(uint8_t code, bytes data, View prefix = {}, Clock::time_point until = Clock::now() + timeout) {
        // Coalesce the ETH envelope with the IPC header instead of shifting
        // a multi-MiB response. Two list lengths, request ID and split flag.
        constexpr size_t max_prefix = 4 + 4 + 9 + 1;
        require(prefix.size() <= max_prefix && data.size() <= max_message - prefix.size(),
                "oversized outgoing peer packet");
        uint8_t frame[5 + max_prefix]{code};
        intx::be::unsafe::store(frame + 1, uint32_t(prefix.size() + data.size()));
        if (!prefix.empty())
            std::copy(prefix.begin(), prefix.end(), frame + 5);
        transfer(frame, 5 + prefix.size(), true, until, {data.data(), data.size()});
    }
    void disconnect(uint8_t reason) {
        // Give the helper a bounded opportunity to flush the Disconnect.
        send(253, bytes{reason});
        shutdown(fd, SHUT_WR);
        for (int i = 0; i < 25; ++i) {
            if (waitpid(pid, nullptr, WNOHANG) == pid) {
                pid = -1;
                return;
            }
            usleep(2000);
        }
    }
    bool ready(int millis, int dispatch = -1) {
        pollfd p[]{{fd, POLLIN, 0}, {dispatch, POLLIN, 0}};
        auto n = poll(p, dispatch < 0 ? 1 : 2, millis);
        if (n < 0 && errno == EINTR)
            return false;
        require(n >= 0, "peer poll failed");
        // Give a queued call the next turn even if the socket also has
        // traffic. The caller disables dispatch while waiting for its reply.
        if (p[1].revents) {
            require(p[1].revents == POLLIN, "peer dispatch closed");
            return false;
        }
        return p[0].revents != 0;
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
    bytes receive(uint8_t expected, unsigned version = 69, const Header *advertised = nullptr,
                  BlockRange *range = nullptr, const SyncBlock *block = nullptr, unsigned snap = 0) {
        auto until = Clock::now() + timeout;
        for (int packets = 0; packets < 256; ++packets) {
            auto [code, data] = read_packet(until);
            if (code == expected)
                return data;
            require(expected != 0 && expected != negotiated, "expected peer handshake first");
            if (pool_reply && (code == 9 || code == 20)) {
                // Apply the live peer limits across successive download requests.
                auto now = Clock::now();
                if (now - pool_window > std::chrono::seconds(1)) {
                    pool_window = now;
                    pool_requests = pool_received = pool_served = 0;
                }
                pool_received += data.size();
                require(++pool_requests <= 128 && pool_received <= (32u << 20), "peer packet rate");
                bytes prefix;
                auto result = pool_reply(code, data, version, prefix);
                pool_served += prefix.size() + result.size();
                require(pool_served <= (128u << 20), "peer response rate");
                // The responder has released the node lock. Preserve the
                // outstanding request's deadline across the entire write.
                send(code + 1, std::move(result), prefix, until);
                continue;
            }
            switch (code) {
            case interrupted:
                require(data.size() == 1 && !data[0], "invalid transport interruption");
                throw Interrupted{};
            case 2:
            case 8: // Transaction announcements.
                break;
            case 17:
                require(range, "unexpected block range update");
                *range = BlockRange::decode(single_list(data));
                break;
            case 3:
            case 5:
            case 9:
            case 15:
            case 18:
            case 20:
            case snap_base:
            case snap_base + 2:
            case snap_base + 4:
            case snap_base + 6:
            case snap_base + 8: {
                // A remote peer may probe the advertised block while our
                // own request is in flight.
                auto v = single_list(data);
                uint64_t id;
                require(rlp::decode(v, id), "malformed remote request");
                if (advertised && (code == 5 || code == 15)) {
                    send(code + 1, serve_sync_block(code, version, id, v, *advertised, block));
                    break;
                }
                bytes reply = rlp::encode(id);
                if (code == 20) {
                    require(version >= 72, "unexpected GetCells request");
                    sublist(v);
                    auto mask = take(v);
                    require(!mask.is_list && mask.payload.size() == 16 && v.empty(),
                            "invalid GetCells mask");
                    reply += list({}) + list({});
                    reply.append(mask.raw);
                    send(21, list(reply));
                    break;
                }
                if (code == 15 && version >= 70)
                    reply += rlp::encode(uint64_t{0});
                if (code == snap_base || code == snap_base + 2)
                    reply += list({});
                bytes items;
                if (code == 3 && advertised) {
                    auto args = sublist(v);
                    auto origin = take(args);
                    uint64_t count = 0, skip = 0, reverse = 0;
                    require(v.empty() && rlp::decode_multi(args, count, skip, reverse) && args.empty() &&
                                reverse <= 1 && !origin.is_list,
                            "bad GetBlockHeaders during sync");
                    if (block)
                        items = block->headers(origin.raw, count, skip, reverse);
                    else {
                        bool match;
                        if (origin.payload.size() == 32)
                            match = fixed<Hash>(origin.payload) == advertised->hash;
                        else {
                            uint64_t number;
                            auto value = origin.raw;
                            require(rlp::decode(value, number), "bad header origin during sync");
                            match = number == uint64_t(advertised->number);
                        }
                        if (count && match)
                            items = advertised->encode();
                    }
                } else if (code == snap_base + 4) {
                    auto hashes = sublist(v);
                    uint64_t budget;
                    require((snap == 1 || snap == 2) && rlp::decode(v, budget) && v.empty(),
                            "invalid bytecode request during sync");
                    // Like Geth, omit unavailable code but return every empty
                    // code match. RLP framing consumes no raw code budget.
                    for (size_t i = 0; i < 1024 && !hashes.empty(); ++i) {
                        Hash hash;
                        require(rlp::decode(hashes, hash), "bad code hash during sync");
                        if (hash == evmone::state::Account::EMPTY_CODE_HASH)
                            items += uint8_t{0x80};
                    }
                } else if (code == 18 || code == snap_base + 8) {
                    auto hashes = sublist(v);
                    uint64_t limit = max_message;
                    require(advertised && (code == 18 ? version >= 71 :
                                             snap == 2 && rlp::decode(v, limit)) && v.empty(),
                            "invalid access list request during sync");
                    send(code + 1, list(reply + sync_access_lists(hashes, limit, *advertised, block)));
                    break;
                }
                send(code + 1, list(reply + list(items)));
                break;
            }
            default:
                throw Invalid("unexpected eth message");
            }
        }
        throw Invalid("peer flooded unsolicited messages");
    }
};

// Active sessions keep one socket reader. The sync worker can issue one
// request at a time without opening a competing connection to the same node.
struct Queries {
    // Node mutex protects the latest advertised range.
    BlockRange range;
    std::optional<Hash> remote;
    Json info;
    struct Call {
        uint8_t code;
        bytes fields;
        std::promise<bytes> response;
    };
    std::mutex mutex;
    std::optional<Call> queued;
    std::stop_source retired;
    bool closed = false;

  private:
    // One token per queued call. Both operations run under mutex, so
    // pop cannot miss a token or leave a stale one for the next call.
    int reader = -1, writer = -1;
    bool notify(bool post) noexcept {
        if (reader < 0)
            return true;
        uint64_t token = 1;
        ssize_t n;
        do {
            n = post ? ::write(writer, &token, sizeof(token)) : ::read(reader, &token, sizeof(token));
        } while (n < 0 && errno == EINTR);
        return n == ssize_t(sizeof(token)) && token == 1;
    }

  public:
    Queries() {
        // If the descriptor limit is reached, keep the original periodic
        // queue check. A failed notification setup must not drop a peer.
#ifdef __linux__
        reader = writer = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
#else
        // Avoid leaking either pipe end into a concurrent transport spawn.
        std::lock_guard lock(Transport::spawn_lock);
        int fds[2];
        if (pipe(fds) != 0)
            return;
        for (int fd : fds) {
            if (fcntl(fd, F_SETFD, FD_CLOEXEC) == -1 || fcntl(fd, F_SETFL, O_NONBLOCK) == -1) {
                ::close(fds[0]);
                ::close(fds[1]);
                return;
            }
        }
        reader = fds[0];
        writer = fds[1];
#endif
    }
    ~Queries() {
        if (reader >= 0)
            ::close(reader);
        if (writer != reader)
            ::close(writer);
    }
    int dispatch_fd() const noexcept { return reader; }
    void close() {
        std::lock_guard lock(mutex);
        closed = true;
        if (queued)
            notify(false);
        queued.reset();
    }
    std::optional<Call> pop() {
        std::lock_guard lock(mutex);
        if (queued)
            require(notify(false), "missing peer dispatch");
        return std::exchange(queued, std::nullopt);
    }
    bytes query(uint8_t code, bytes fields, std::stop_token stop) {
        if (stop.stop_requested())
            throw Missing("sync stopped");
        std::future<bytes> result;
        {
            std::lock_guard lock(mutex);
            require(!closed && !queued && !retired.stop_requested(), "peer busy or closed");
            result = queued.emplace(Call{code, std::move(fields), {}}).response.get_future();
            if (!notify(true)) {
                queued.reset();
                throw Invalid("cannot signal peer");
            }
        }
        // A popped request belongs to the socket reader. A timeout on this
        // future alone would leave that session waiting for a reply forever.
        // Retire it even when a partial packet has blocked the reader.
        std::stop_callback cancel(stop, [this] { retired.request_stop(); });
        if (result.wait_for(std::chrono::seconds(4)) != std::future_status::ready) {
            retired.request_stop();
            throw Invalid("peer request timeout");
        }
        if (stop.stop_requested())
            throw Missing("sync stopped");
        try {
            return result.get();
        } catch (const std::future_error &) {
            throw Invalid("peer closed during sync");
        }
    }
};

struct Peer {
    Transport transport;
    struct Interrupt {
        Transport &stream;
        void operator()() const noexcept { stream.interrupt(); }
    };
    // Register before negotiation can block. Destruction waits for an
    // in-flight callback before the transport can close or reuse its fd.
    std::stop_callback<Interrupt> cancel;
    Header advertised;
    std::shared_ptr<const SyncBlock> sync_block;
    std::optional<Hash> remote;
    std::string client_name;
    unsigned version = 0, snapshot = 0;
    uint64_t request = 0;
    BlockRange range;
    Peer(const std::string &binary, const std::string &url, const Header &genesis, uint64_t network,
         const Header *tip = nullptr, int accepted = -1, View key = {}, const PeerForks &forks = {},
         unsigned max_snapshot = 2, std::stop_token stop = {},
         const std::function<bool(View)> &accept_peer = {},
         uint64_t earliest = 0, bool local_node = false)
        : transport(binary, url, accepted, max_snapshot, local_node, forks.max_eth),
          cancel(stop, Interrupt{transport}), advertised(tip ? *tip : genesis) {
        if (accepted >= 0 || local_node)
            transport.send(255, bytes{key});
        auto caps = transport.receive(negotiated);
        require((local_node ? (caps.size() >= 66 && caps.size() <= 2114) :
                              caps.size() == (accepted >= 0 ? 66u : 2u)) &&
                    caps[0] >= 69 && caps[0] <= (max_snapshot == 1 ? 71 : forks.max_eth) &&
                    caps[1] <= max_snapshot,
                "invalid negotiated versions");
        if (local_node) {
            remote = digest(View{caps}.substr(2, 64));
            client_name.assign(reinterpret_cast<const char *>(caps.data() + 66), caps.size() - 66);
            require(std::all_of(client_name.begin(), client_name.end(), [](unsigned char ch) {
                return ch >= 32 && ch < 127;
            }), "invalid client name");
        }
        if (accepted >= 0 && accept_peer && !accept_peer(View{caps}.substr(2, 64))) {
            transport.disconnect(4);
            throw Invalid("inbound session limit");
        }
        version = caps[0];
        snapshot = caps[1];
        // Offline Orbit fetches have a genesis-active fork schedule.
        auto fork = forks.current;
        if (fork.empty()) {
            bytes sum(4, 0);
            intx::be::unsafe::store(sum.data(), uint32_t(crc32(0, genesis.hash.bytes, 32)));
            fork = rlp::encode_tuple(sum, uint64_t{0});
        }
        auto status = rlp::encode(uint64_t{version}) + rlp::encode(network) +
                      rlp::encode(genesis.hash) + fork + rlp::encode(earliest) +
                      rlp::encode(uint64_t(advertised.number)) + rlp::encode(advertised.hash);
        transport.send(0, list(status));
        auto raw = transport.receive(0);
        auto body = single_list(raw);
        uint64_t remote_version, id;
        Hash chain{};
        require(rlp::decode_multi(body, remote_version, id, chain) && remote_version == version &&
                    id == network && chain == genesis.hash,
                "incompatible peer chain or fork");
        auto remote = take(body).raw;
        require(remote == View(fork) || forks.accepts(remote), "incompatible peer fork ID");
        range = BlockRange::decode(body);
        std::fprintf(stderr, "eth/%u snap/%u peer %.20s... range %" PRIu64 "-%" PRIu64 "\n",
                     version, snapshot, url.c_str(), range.first, range.last);
    }
    bytes exchange(uint8_t code, bytes request_body) {
        transport.send(code, list(rlp::encode(++request) + request_body));
        auto raw = transport.receive(code + 1, version, &advertised, &range, sync_block.get(), snapshot);
        auto body = single_list(raw);
        uint64_t reply;
        require(rlp::decode(body, reply) && reply == request, "wrong eth request ID");
        return bytes{body};
    }
    // Returns concatenated RLP fields following the response request ID.
    bytes snap_query(uint8_t code, bytes fields) {
        require(snapshot && (code == 0 || code == 2 || code == 4 || (code == 6 && snapshot == 1) ||
                             (code == 8 && snapshot == 2)),
                "unsupported snap request");
        return exchange(snap_base + code, std::move(fields));
    }
    // Returns the concatenated RLP block receipt lists.
    bytes receipts(bytes hashes, uint64_t first_receipt, bool &incomplete) {
        require(version >= 70 || !first_receipt, "peer does not support partial receipts");
        if (version >= 70)
            hashes = rlp::encode(first_receipt) + hashes;
        auto raw = exchange(15, std::move(hashes));
        View fields = raw;
        uint64_t flag = 0;
        if (version >= 70)
            require(rlp::decode(fields, flag) && flag <= 1, "invalid partial receipts flag");
        incomplete = flag;
        auto items = single_list(fields);
        require(!items.empty(), "peer lacks requested receipts");
        return bytes{items};
    }
    bytes query(uint8_t code, bytes request_body, std::stop_token stop = {}) {
        if (stop.stop_requested())
            throw Missing("sync stopped");
        auto raw = exchange(code, std::move(request_body));
        auto items = single_list(raw);
        // Empty ETH header and body lists are valid misses. The downloader
        // decides whether to try this provider again for a different range.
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
