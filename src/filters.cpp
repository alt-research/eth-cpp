#include "filters.hpp"
#include "rpc_fields.hpp"
#include "trace.hpp"

namespace eth {
using namespace std::chrono_literals;
void EventLog::add(ChainEvent event) {
    ++next;
    bytes_kept += event.raw.size();
    rows.push_back(std::move(event));
    while (rows.size() > capacity || bytes_kept > 8 * 1024 * 1024) {
        bytes_kept -= rows.front().raw.size();
        rows.pop_front();
    }
}

LogRange log_range(const Json &query, int64_t earliest) {
    require(query.is_object(), "expected log criteria");
    LogRange range;
    // EIP-1474 spells EIP-234's blockHash selector as blockhash.
    auto block = query.find("blockHash");
    if (auto alias = query.find("blockhash"); alias != query.end()) {
        require(block == query.end(), "duplicate block hash selector");
        block = alias;
    }
    if (block != query.end()) {
        require(!query.contains("fromBlock") && !query.contains("toBlock"),
                "invalid argument 0: cannot specify both BlockHash and FromBlock/ToBlock, "
                "choose one or the other");
        range.block = rpc_hash(*block);
        return range;
    }

    // BlockNumberOrTagForRange excludes pending, hashes and EIP-1898
    // objects. In particular a 64-digit value cannot name a side branch.
    auto bound = [&](const char *key) -> std::optional<int64_t> {
        auto it = query.find(key);
        if (it == query.end() || *it == "latest" || *it == "safe" || *it == "finalized")
            return {};
        if (*it == "earliest")
            return earliest;
        const auto n = rpc_index(*it);
        require(n <= INT64_MAX, "filter block number exceeds int64");
        return static_cast<int64_t>(n);
    };
    range.first = bound("fromBlock");
    range.last = bound("toBlock");
    require(!range.first || !range.last || *range.first <= *range.last, "invalid block range params");
    return range;
}

namespace {
RpcFilter make_filter(std::string_view name, const Json &params, size_t start, uint64_t next) {
    const auto count = params.size() - start;
    if (name == "eth_newBlockFilter" || name == "newHeads" || name == "syncing") {
        require(count == 0, "unexpected filter arguments");
        return {name == "newHeads"  ? RpcFilter::Heads
                : name == "syncing" ? RpcFilter::Syncing
                                    : RpcFilter::Blocks,
                next};
    }
    if (name == "eth_newPendingTransactionFilter" || name == "newPendingTransactions") {
        require(count == 0 || (count == 1 && (params[start].is_boolean() || params[start].is_null())),
                "expected fullTx boolean");
        RpcFilter filter(RpcFilter::Pending, next);
        filter.full = count && params[start] == true;
        return filter;
    }
    if (name == "logs" || name == "eth_newFilter") {
        require((count == 0 && name == "logs") || (count == 1 && params[start].is_object()),
                "expected log criteria");
        RpcFilter filter(RpcFilter::Logs, next);
        auto &query = filter.criteria = count ? params[start] : Json::object();
        require(query.dump().size() <= 16384, "filter too large");
        filter.range = log_range(query);
        validate_log_filter(query);
        return filter;
    }
    if (name == "transactionReceipts") {
        require(count == 0 || (count == 1 && params[start].is_object()), "expected receipt filter");
        RpcFilter filter(RpcFilter::Receipts, next);
        if (count && !params[start].empty()) {
            // A misspelled selector must never silently subscribe to every receipt.
            require(params[start].size() == 1 && params[start].contains("transactionHashes"),
                    "unknown receipt filter field");
            const auto &hashes = params[start].at("transactionHashes");
            require(hashes.is_array() && hashes.size() <= 200, "expected up to 200 hashes");
            for (const auto &hash : hashes)
                filter.transactions.insert(rpc_hash(hash));
        }
        return filter;
    }
    throw RpcError(-32602, "unknown subscription");
}

RpcError missing_filter() {
    return RpcError(-32000, "filter not found");
}
} // namespace

void FilterSet::expire() {
    auto now = std::chrono::steady_clock::now();
    if (filters.empty() || now < next_expiry)
        return;
    next_expiry = now + 5min;
    std::erase_if(filters, [&](const auto &item) {
        auto deadline = item.second.used + 5min;
        if (deadline <= now)
            return true;
        next_expiry = std::min(next_expiry, deadline);
        return false;
    });
    if (filters.empty())
        source.reset();
}

Json Node::filter_request(const std::string &method, const Json &params, FilterSet *connection) {
    require(params.is_array(), "expected filter arguments");
    if (!connection && !polling)
        polling = std::make_shared<FilterSet>();
    auto &group = connection ? *connection : *polling;
    auto &filters = group.filters;
    auto now = std::chrono::steady_clock::now();
    bool subscribe = method == "eth_subscribe";
    const bool trace = method == "debug_subscribe";
    if (subscribe || trace || method.starts_with("eth_new")) {
        if (filters.size() + group.traces.size() + group.completed.size() >= (connection ? 128u : 256u))
            throw RpcError(-32005, "too many filters");
        if (trace) {
            if (str(params.at(0)) != "traceChain")
                throw RpcError(-32601, "unknown debug subscription");
            require(params.size() == 3 || params.size() == 4,
                    "expected start, end and optional trace options");
            auto endpoint = [&](const Json &tag) {
                require(tag != "pending", "traceChain requires canonical blocks");
                if (tag != "earliest" && tag != "latest" && tag != "safe" && tag != "finalized")
                    require(payload_quantity(tag) <= INT64_MAX, "block number larger than int64");
                auto hash = resolve_tag(tag);
                if (!db.has(hash))
                    throw RpcError(-32000, "block not found");
                auto header = db.header(hash);
                if (db.canonical(header.number) != hash)
                    throw RpcError(-32000, "noncanonical block");
                return header;
            };
            auto start = endpoint(params[1]).number;
            auto end = endpoint(params[2]);
            if (start >= end.number)
                throw RpcError(-32000, "end block (#" + std::to_string(end.number) +
                                           ") needs to come after start block (#" +
                                           std::to_string(start) + ")");
            if (start < db.state_floor)
                throw RpcError(-32000, "parent state unavailable");
            auto opts = params.size() == 4 && !params[3].is_null() ? params[3] : Json::object();
            require(opts.dump().size() <= 16384, "trace options too large");
            // Validate named tracer configs now, even for an empty range.
            TraceBudget budget(opts);
            auto name = opts.value("tracer", "");
            if (name == "muxTracer")
                mux_options(opts);
            else if (!name.empty() && name != "opcodeTracer") {
                auto &config = opts["tracerConfig"];
                if (config.is_null())
                    config = Json::object();
                mux_options(Json{{"tracerConfig", {{name, config}}}});
            }
            group.traces.emplace(++group.counter, FilterSet::TraceChain{start + 1, end.number, end.hash,
                                                                        std::move(opts)});
            return qty(group.counter);
        }
        auto source = db.events.lock();
        if (!source)
            source = std::make_shared<EventLog>();
        const auto &name = subscribe ? str(params.at(0)) : method;
        require(!subscribe || !name.starts_with("eth_"), "unknown subscription");
        auto filter = make_filter(name, params, subscribe ? 1 : 0, source->next);
        if (filter.kind == RpcFilter::Pending) {
            filter.pending = source->pending.lock();
            if (!filter.pending) {
                filter.pending = std::make_shared<EventLog::Pending>();
                for (auto *tx : executable(db.header(db.tag("latest"))))
                    filter.pending->insert(tx->id);
                source->pending = filter.pending;
            }
        }
        group.source = source;
        db.events = source;
        filters.emplace(++group.counter, std::move(filter));
        return qty(group.counter);
    }
    require(params.size() == 1, "expected a filter identifier");
    if (method == "debug_unsubscribe") {
        auto id = payload_quantity(params[0]);
        if (group.traces.erase(id) || group.completed.erase(id))
            return true;
        throw RpcError(-32000, "subscription not found");
    }
    auto id = rpc_index(params[0]);
    if (method == "eth_uninstallFilter" || method == "eth_unsubscribe") {
        bool removed = filters.erase(id) != 0;
        if (filters.empty())
            group.source.reset();
        return removed;
    }
    auto it = filters.find(id);
    if (it == filters.end())
        throw missing_filter();
    auto &filter = it->second;
    filter.used = now;
    if (method == "eth_getFilterLogs") {
        if (filter.kind != RpcFilter::Logs)
            throw missing_filter();
        auto query = filter.criteria;
        // Watchers can be installed before the requested blocks exist.
        const auto tip = db.header(db.tag("latest")).number;
        if (filter.range.first && *filter.range.first > tip)
            return Json::array();
        if (filter.range.last && *filter.range.last > tip)
            query["toBlock"] = "latest";
        return logs(query);
    }
    if (filter.cursor < group.source->next - group.source->rows.size()) {
        filters.erase(it);
        if (filters.empty())
            group.source.reset();
        throw missing_filter();
    }
    return changes(filter, *group.source);
}

Json Node::changes(RpcFilter &filter, const EventLog &events) {
    auto result = Json::array();
    if (filter.kind == RpcFilter::Syncing) {
        auto sync = request("eth_syncing", Json::array());
        bool active = sync != false;
        if (filter.syncing != active) {
            filter.syncing = active;
            result.push_back(active ? Json{{"syncing", true}, {"status", std::move(sync)}}
                                    : Json(false));
        }
        filter.cursor = events.next;
        return result;
    }
    const auto oldest = events.next - events.rows.size();
    if (filter.cursor < oldest)
        throw missing_filter();
    auto cursor = filter.cursor;
    // Limit work while holding the node mutex. Never split a block across
    // batches. Consumers that fall behind the ring must resubscribe.
    while (cursor < events.next && result.size() < 1024 && cursor - filter.cursor < 1024) {
        const auto &event = events.rows[cursor++ - oldest];
        if (event.kind == ChainEvent::Pending) {
            if (filter.kind == RpcFilter::Pending) {
                // Full subscribers can share the original signature recovery.
                auto from = event.sender ? View{event.sender->bytes, 20} : View{};
                result.push_back(filter.full ? tx_json(event.raw, nullptr, 0, from)
                                             : Json(hex_data(event.hash)));
            }
            continue;
        }
        if (filter.kind == RpcFilter::Logs) {
            const auto &range = filter.range;
            const auto number = db.header(event.hash).number;
            if ((range.first && number < *range.first) || (range.last && number > *range.last) ||
                (range.block && event.hash != *range.block))
                continue;
            auto query = filter.criteria;
            if (!range.block) {
                query.erase("fromBlock");
                query.erase("toBlock");
                query["blockHash"] = hex_data(event.hash);
            }
            for (auto &log : logs(query)) {
                log["removed"] = event.kind == ChainEvent::Removed;
                result.push_back(std::move(log));
            }
        } else if (event.kind == ChainEvent::Added) {
            if (filter.kind == RpcFilter::Blocks)
                result.push_back(hex_data(event.hash));
            else if (filter.kind == RpcFilter::Heads)
                result.push_back(db.header(event.hash).json());
            else if (filter.kind == RpcFilter::Receipts) {
                auto block = db.block(event.hash);
                auto list = receipt_list(block, db.receipts(event.hash), db.senders(block));
                if (!filter.transactions.empty())
                    list.erase(std::remove_if(list.begin(), list.end(),
                                              [&](const auto &item) {
                                                  return !filter.transactions.contains(
                                                      field<Hash>(item.at("transactionHash")));
                                              }),
                               list.end());
                if (!list.empty())
                    result.push_back(std::move(list));
            }
        }
    }
    filter.cursor = cursor;
    return result;
}

std::vector<std::string> Node::notifications(FilterSet &connection) {
    std::vector<std::string> result;
    size_t total = 0;
    auto emit = [&](const char *method, uint64_t id, Json &&item) {
        Json message{{"jsonrpc", "2.0"}, {"method", method}};
        auto &params = message["params"];
        params["subscription"] = qty(id);
        params["result"] = std::move(item);
        total += result.emplace_back(message.dump()).size();
        if (result.size() > 4096 || total > 8 * 1024 * 1024)
            throw RpcError(-32005, "subscriber too slow");
    };
    for (auto &[id, filter] : connection.filters) {
        if (filter.kind != RpcFilter::Syncing && filter.cursor == connection.source->next)
            continue;
        for (auto &item : changes(filter, *connection.source))
            emit("eth_subscription", id, std::move(item));
    }
    // Replay at most one block per read/write cycle, alternating between
    // streams. No history or pending results accumulate behind a slow socket.
    if (!connection.traces.empty()) {
        auto it = connection.traces.upper_bound(connection.last_trace);
        if (it == connection.traces.end())
            it = connection.traces.begin();
        auto &[id, stream] = *it;
        connection.last_trace = id;
        if (db.canonical(stream.end) != stream.anchor)
            throw RpcError(-32000, "traceChain end block is no longer canonical");
        if (stream.next <= db.state_floor)
            throw RpcError(-32000, "traceChain parent state unavailable");
        auto hash = db.canonical(stream.next);
        if (!db.body_available(hash))
            throw RpcError(-32000, "traceChain block body unavailable");
        const bool last = stream.next == stream.end;
        // Each replay starts from that block's stored parent state. There
        // is no VM work to carry forward through an empty intermediate.
        if (last || db.header(hash).tx_root != EMPTY_MPT_HASH) {
            Json block{{"block", qty(stream.next)}, {"hash", hex_data(hash)}};
            block["traces"] =
                trace_past("debug_traceBlockByHash", Json::array({hex_data(hash), stream.options}));
            emit("debug_subscription", id, std::move(block));
        }
        if (last) {
            connection.completed.insert(id);
            connection.traces.erase(it);
        } else
            ++stream.next;
    }
    return result;
}
} // namespace eth
