#include "peer.hpp"
#include <thread>
#include <unordered_set>

namespace eth {
namespace {
using namespace std::chrono_literals;
using wire::Clock;
constexpr size_t soft_limit = 2 << 20;
constexpr size_t max_tx = 4 << 20;

uint8_t type(View raw) {
    require(!raw.empty(), "empty network transaction");
    return raw.front() >= 0xc0 ? 0 : raw.front();
}

bool take_first_is_list(View raw) {
    auto body = single_list(raw.substr(1));
    return take(body).is_list;
}

Hash network_id(View raw) {
    if (raw.front() == 3 || raw.front() == 6) {
        auto envelope = single_list(raw.substr(1));
        auto body = take(envelope);
        if (body.is_list) {
            bytes signed_tx(1, raw.front());
            signed_tx.append(body.raw);
            return transaction_id(signed_tx);
        }
    }
    return transaction_id(raw);
}

// EIP-7642 transfers an explicit type and omits the bloom. Frame receipts
// already contain [cumulativeGas, payer, results] without a bloom.
bytes network_receipts(View raw) {
    bytes out;
    auto rows = single_list(raw);
    while (!rows.empty()) {
        auto item = take(rows);
        require(item.is_list || !item.payload.empty(), "empty receipt");
        uint64_t kind = item.is_list ? 0 : item.payload.front();
        auto fields = item.is_list ? item.payload : single_list(item.payload.substr(1));
        auto wire = rlp::encode(kind);
        if (kind != 6) {
            wire.append(take(fields).raw);
            wire.append(take(fields).raw);
            require(take(fields).payload.size() == 256, "receipt bloom");
        }
        wire.append(fields);
        out += list(wire);
    }
    return list(out);
}

struct Announcement {
    uint8_t kind;
    uint64_t size;
    Hash id;
};
struct SessionCount {
    unsigned &count;
    std::mutex &lock;
    SessionCount(unsigned &n, std::mutex &m) : count(n), lock(m) {
        std::lock_guard guard(lock);
        ++count;
    }
    ~SessionCount() {
        std::lock_guard guard(lock);
        --count;
    }
};
} // namespace

// Called with the node lock held. Never block the RPC server on socket I/O.
bytes Node::serve_query(uint8_t code, View data) {
    auto fields = single_list(data);
    uint64_t id;
    require(rlp::decode(fields, id), "missing request ID");
    auto args = single_list(fields);
    bytes out;
    if (code == 3) {
        auto origin = take(args);
        uint64_t limit, skip, reverse;
        require(rlp::decode_multi(args, limit, skip, reverse) && args.empty() && reverse <= 1,
                "bad GetBlockHeaders");
        auto start = [&]() -> Hash {
            if (!origin.is_list && origin.payload.size() == 32)
                return fixed<Hash>(origin.payload);
            uint64_t n;
            auto v = origin.raw;
            require(rlp::decode(v, n) && v.empty(), "bad header origin");
            return n <= INT64_MAX ? db.canonical(n) : Hash{};
        }();
        if (db.has(start)) {
            auto n = db.header(start).number;
            if (db.canonical(n) == start)
                for (size_t i = 0; i < std::min<uint64_t>(limit, 192); ++i) {
                    auto hash = db.canonical(n);
                    if (hash == Hash{})
                        break;
                    out += db.header(hash).encode();
                    if (skip >= uint64_t(reverse ? n : INT64_MAX - n))
                        break;
                    n += reverse ? -int64_t(skip + 1) : int64_t(skip + 1);
                }
        }
    } else {
        auto cap = code == 9 ? 256 : 128;
        std::unordered_map<Hash, const PoolTx *> pending;
        if (code == 9)
            for (auto &tx : pool)
                pending.emplace(tx.id, &tx);
        for (int i = 0; i < cap && !args.empty() && out.size() < soft_limit; ++i) {
            Hash hash;
            require(rlp::decode(args, hash), "bad request hash");
            bytes item;
            if (code == 9) {
                auto it = pending.find(hash);
                if (it == pending.end())
                    continue;
                auto data = it->second->network();
                item = data.front() >= 0xc0 ? bytes{data} : rlp::encode(bytes{data});
            } else {
                if (!db.has(hash) || db.canonical(db.header(hash).number) != hash)
                    continue;
                if (code == 5) {
                    auto raw = db.block(hash).encode();
                    auto body = single_list(raw);
                    take(body);
                    item = list(bytes{body});
                } else
                    item = network_receipts(db.receipts(hash));
            }
            if (item.size() > wire::max_message - 32 - out.size())
                break;
            out += item;
        }
    }
    return list(rlp::encode(id) + list(out));
}

void Node::peer_session(const std::string &binary, const std::string &url, std::mutex &lock,
                        std::stop_token stop) {
    std::unique_lock guard(lock);
    auto genesis = db.header(db.canonical(0));
    auto tip = db.header(db.tag("latest"));
    guard.unlock();
    wire::Peer peer(binary, url, genesis, db.chain.id, &tip);
    SessionCount active(connected, lock);
    auto &stream = peer.transport;
    std::unordered_set<Hash> known;
    std::deque<Announcement> requested;
    auto next = Clock::now(), range = next + 2min, deadline = Clock::time_point::max();
    auto window = next;
    unsigned packets = 0;
    size_t received = 0;
    while (!stop.stop_requested()) {
        auto now = Clock::now();
        require(now < deadline, "pooled transaction timeout");
        require(known.size() <= 65536, "peer transaction history limit");
        if (now >= next) {
            bytes types, sizes, ids, update;
            {
                std::lock_guard read(lock);
                if (now >= range) {
                    auto latest = db.header(db.tag("latest"));
                    if (latest.hash != tip.hash) {
                        tip = latest;
                        update = rlp::encode_tuple(uint64_t{0}, uint64_t(tip.number), tip.hash);
                    }
                    range = now + 2min;
                }
                if (sync_target() == Hash{})
                    for (auto &tx : pool) {
                        if (!known.insert(tx.id).second)
                            continue;
                        types.push_back(type(tx.raw));
                        sizes += rlp::encode(uint64_t(tx.network().size()));
                        ids += rlp::encode(tx.id);
                        if (types.size() >= 256)
                            break;
                    }
            }
            if (!update.empty())
                stream.send(17, std::move(update));
            if (!types.empty())
                stream.send(8, list(rlp::encode(types) + list(sizes) + list(ids)));
            next = now + 250ms;
        }
        if (!stream.ready(200))
            continue;
        auto [code, data] = stream.read_packet(Clock::now() + wire::timeout);
        if (now - window > 1s) {
            window = now;
            received = packets = 0;
        }
        received += data.size();
        require(++packets <= 128 && received <= 32 * 1024 * 1024, "peer packet rate");
        if (code == 3 || code == 5 || code == 9 || code == 15) {
            bytes result;
            {
                std::lock_guard read(lock);
                result = serve_query(code, data);
            }
            stream.send(code + 1, std::move(result));
            continue;
        }
        auto fields = single_list(data);
        if (code == 17) {
            uint64_t first, last;
            Hash hash;
            require(rlp::decode_multi(fields, first, last, hash) && fields.empty() &&
                        first <= last && hash != Hash{},
                    "bad BlockRangeUpdate");
        } else if (code == 8) {
            auto types = take(fields);
            auto sizes = sublist(fields), ids = sublist(fields);
            require(!types.is_list && types.payload.size() <= 4096 && fields.empty(),
                    "bad transaction announcement");
            bytes query;
            {
                std::lock_guard read(lock);
                const bool fetch = requested.empty() && sync_target() == Hash{};
                size_t total = 0;
                std::unordered_set<Hash> local;
                if (fetch)
                    for (auto &tx : pool)
                        local.insert(tx.id);
                for (auto kind : types.payload) {
                    uint64_t size;
                    Hash hash;
                    require(rlp::decode(sizes, size) && rlp::decode(ids, hash),
                            "short transaction announcement");
                    if (!fetch || !size || size > max_tx || total >= soft_limit || kind > 6 ||
                        requested.size() >= 128 || local.contains(hash) || !known.insert(hash).second ||
                        db.transaction_block(hash) != Hash{})
                        continue;
                    total += size;
                    requested.push_back({kind, size, hash});
                    query += rlp::encode(hash);
                }
                require(sizes.empty() && ids.empty(), "extra transaction announcements");
            }
            if (!query.empty()) {
                deadline = Clock::now() + wire::timeout;
                stream.send(9, list(rlp::encode(++peer.request) + list(query)));
            }
        } else if (code == 2 || code == 10) {
            if (code == 10) {
                uint64_t id;
                require(!requested.empty() && rlp::decode(fields, id) && id == peer.request,
                        "unsolicited pooled transactions");
                fields = single_list(fields);
            }
            size_t count = 0;
            while (!fields.empty()) {
                require(++count <= 1024, "oversized transaction list");
                auto tx = take(fields);
                auto raw = tx.is_list ? tx.raw : tx.payload;
                auto kind = type(raw);
                require(tx.is_list == (kind == 0) && raw.size() <= max_tx, "bad wire envelope");
                if (code == 2)
                    require(kind != 3 && (kind != 6 || !take_first_is_list(raw)),
                            "blob broadcast without announcement");
                auto hash = network_id(raw);
                if (code == 10) {
                    // Missing transactions can be omitted, but replies must
                    // remain an ordered subset of the actual request.
                    while (!requested.empty() && requested.front().id != hash)
                        requested.pop_front();
                    require(!requested.empty() && requested.front().kind == kind &&
                                requested.front().size == raw.size(),
                            "unannounced pooled transaction");
                    requested.pop_front();
                }
                known.insert(hash);
                std::lock_guard write(lock);
                if (sync_target() == Hash{}) {
                    try {
                        admit(bytes{raw}, false, &hash);
                    } catch (const RpcError &) {
                        // A different local nonce or base fee is normal.
                    }
                }
            }
            if (code == 10) {
                requested.clear();
                deadline = Clock::time_point::max();
            }
        } else
            throw Invalid("unexpected eth message");
    }
}

void Node::run_peers(const std::string &binary, const std::vector<std::string> &urls, unsigned count,
                     std::mutex &lock, std::stop_token stop) {
    count = std::min<unsigned>(count, urls.size());
    try {
        parallel_for(count, count, [&](size_t t) {
            auto i = t;
            while (!stop.stop_requested()) {
                try {
                    peer_session(binary, urls[i], lock, stop);
                } catch (const std::exception &e) {
                    std::cerr << "eth/69 session: " << e.what() << "\n";
                }
                i = i + count < urls.size() ? i + count : t;
                for (int wait = 0; wait < 20 && !stop.stop_requested(); ++wait)
                    std::this_thread::sleep_for(100ms);
            }
        });
    } catch (const std::exception &e) {
        std::cerr << "peer worker: " << e.what() << "\n";
    }
}
} // namespace eth
