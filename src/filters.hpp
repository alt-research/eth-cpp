#pragma once
#include "node.hpp"
#include <chrono>
#include <map>

namespace eth {
struct ChainEvent {
    enum Kind { Added, Removed, Pending };
    Kind kind;
    Hash hash;
    bytes raw;
    // Preserve the verified sender when the transaction leaves the pool.
    std::optional<Address> sender{};
};

// Consumers keep cursors, not copies of the event queue. The last disconnect
// or uninstall releases the journal when there are no other consumers.
struct EventLog {
    static constexpr size_t capacity = 8192;
    // One snapshot of executable hashes shared by pending consumers only.
    // A new subscription starts at the current cursor without a pool replay.
    using Pending = std::unordered_set<Hash>;
    std::weak_ptr<Pending> pending;
    std::deque<ChainEvent> rows;
    uint64_t next = 0;
    size_t bytes_kept = 0;
    void add(ChainEvent event);
};
// An explicit height is fixed. Omitted bounds and named checkpoints
// are resolved against the current chain when reading the history.
struct LogRange {
    std::optional<int64_t> first, last;
    std::optional<Hash> block;
};
LogRange log_range(const Json &criteria, int64_t earliest = 0);

struct RpcFilter {
    enum Kind { Blocks, Heads, Pending, Logs, Receipts, Syncing };
    Kind kind;
    uint64_t cursor;
    std::chrono::steady_clock::time_point used = std::chrono::steady_clock::now();
    bool full = false;
    std::optional<bool> syncing;
    LogRange range;
    Json criteria;
    std::shared_ptr<EventLog::Pending> pending;
    std::unordered_set<Hash> transactions;
    RpcFilter(Kind type, uint64_t next) : kind(type), cursor(next) {}
};
struct FilterSet {
    // Subscription iteration follows registration order on each connection.
    std::map<uint64_t, RpcFilter> filters;
    // Historical trace streams need no event journal. Retain just the ID
    // after the last block so the client can still unsubscribe.
    struct TraceChain {
        int64_t next, end;
        Hash anchor;
        Json options;
    };
    std::map<uint64_t, TraceChain> traces;
    std::unordered_set<uint64_t> completed;
    uint64_t last_trace = 0;
    uint64_t counter = 0;
    std::shared_ptr<EventLog> source;
    std::chrono::steady_clock::time_point next_expiry{};
    void expire();
};
void validate_log_filter(const Json &criteria);
} // namespace eth
