#include "node.hpp"
#include "trie_node.hpp"
#include <memory>
#include <iostream>
#include <chrono>

namespace eth {
namespace {
struct PruneInterrupted {};
// Keys, rather than values, distinguish code, account and storage traversal.
// Identical bytes can have more than one interpretation in a shared store.
enum class Role : int { Code, State, Storage };
using Statement = std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)>;
} // namespace

uint64_t Database::prune_target(uint64_t retain) {
    require(retain > 0, "invalid state retention");
    const auto head = header(tag("latest"));
    auto finalized = header(tag("finalized"));
    require(canonical(finalized.number) == finalized.hash, "noncanonical finalized checkpoint");
    const auto count = uint64_t(head.number) + 1;
    return std::min(uint64_t(finalized.number), count - std::min(count, retain));
}

Json Database::prune(uint64_t retain, const std::function<void()> &yield) {
    const auto next = prune_target(retain);
    int64_t removed = 0;
    if (int64_t(next) <= state_floor)
        return Json{{"oldestBlock", qty(state_floor)}, {"removed", "0x0"}};
    require(!prune_arrivals && sqlite3_get_autocommit(db), "overlapping state maintenance");
    std::vector<Hash> arrivals;
    struct Reset {
        std::vector<Hash> *&slot;
        ~Reset() { slot = nullptr; }
    } reset{prune_arrivals};
    if (yield)
        prune_arrivals = &arrivals;
    // Only the final transaction changes durable objects and the state floor.
    // A crash before the commit leaves a complete, readable old generation.
    sql("BEGIN IMMEDIATE");
    try {
        sql("CREATE TEMP TABLE reachable (h BLOB, role INTEGER, PRIMARY KEY(h,role)) WITHOUT ROWID");
        auto prepare = [&](const char *query) {
            sqlite3_stmt *p = nullptr;
            check(sqlite3_prepare_v2(db, query, -1, &p, nullptr));
            return Statement(p, sqlite3_finalize);
        };
        // Commits during marking affect TEMP tables only. Every cursor is
        // reset before giving other threads access to this connection.
        size_t visits = 0;
        auto handoff = [&] {
            if (!yield)
                return;
            sql("COMMIT");
            yield();
            // A same-chain forkchoice can move the finality label backwards.
            // Defer work if the candidate boundary is no longer safe.
            if (prune_target(retain) < next)
                throw PruneInterrupted{};
            sql("BEGIN IMMEDIATE");
            visits = 0;
        };
        auto bind = [&](sqlite3_stmt *stmt, int i, const std::string &v) {
            check(sqlite3_bind_blob(stmt, i, v.data(), int(v.size()), SQLITE_TRANSIENT));
        };
        auto column = [](sqlite3_stmt *stmt, int i) {
            return View(static_cast<const uint8_t *>(sqlite3_column_blob(stmt, i)),
                        size_t(sqlite3_column_bytes(stmt, i)));
        };
        auto mark = prepare("INSERT OR IGNORE INTO reachable VALUES(?,?)");
        auto visit = [&](auto &&self, View ref, Role role, size_t depth) -> void {
            if (ref == mpt::nil)
                return;
            require(depth <= 64, "invalid trie depth");
            bytes owned;
            if (ref.size() == 33 && ref.front() == 0xa0) {
                Hash id = fixed<Hash>(ref.substr(1));
                if (id == EMPTY_MPT_HASH && role != Role::Code)
                    return;
                if (id == evmone::state::Account::EMPTY_CODE_HASH && role == Role::Code)
                    return;
                if (yield && ++visits >= 1024)
                    handoff();
                check(sqlite3_bind_blob(mark.get(), 1, id.bytes, 32, SQLITE_TRANSIENT));
                check(sqlite3_bind_int(mark.get(), 2, int(role)));
                auto rc = sqlite3_step(mark.get());
                if (rc != SQLITE_DONE)
                    check(rc);
                check(sqlite3_reset(mark.get()));
                if (sqlite3_changes(db) == 0)
                    return;
                owned = object(std::string("s") +
                               std::string(reinterpret_cast<const char *>(id.bytes), 32));
                if (digest(owned) != id)
                    throw Missing("corrupt reachable state object");
                if (role == Role::Code)
                    return;
                ref = owned;
            } else
                require(!ref.empty() && ref.size() < 32 && ref.front() >= 0xc0, "bad embedded node");
            mpt::TrieNode node(ref);
            if (node.branch) {
                for (auto child : node.children)
                    self(self, child, role, depth + 1);
            } else if (!node.leaf)
                self(self, node.tail, role, depth + node.path.size());
            else {
                require(depth + node.path.size() == 64, "invalid leaf depth");
                if (role != Role::State)
                    return;
                auto fields = single_list(take(node.tail).payload);
                take(fields);
                take(fields);
                Hash storage, code;
                require(rlp::decode_multi(fields, storage, code) && fields.empty(),
                        "bad state account");
                self(self, rlp::encode(storage), Role::Storage, 0);
                self(self, rlp::encode(code), Role::Code, 0);
            }
        };
        // Include side branches. Keyset pagination keeps every SQLite cursor
        // local to one lock hold, and never retains a borrowed row across it.
        auto headers = prepare("SELECT k,v FROM kv WHERE k>? AND k<x'69' AND length(k)=33 "
                               "ORDER BY k LIMIT 128");
        std::string after = "h";
        for (;;) {
            bind(headers.get(), 1, after);
            std::vector<Hash> roots;
            size_t count = 0;
            for (;;) {
                auto rc = sqlite3_step(headers.get());
                if (rc == SQLITE_DONE)
                    break;
                if (rc != SQLITE_ROW)
                    check(rc);
                auto k = column(headers.get(), 0);
                auto h = Header::decode(column(headers.get(), 1), chain);
                if (h.hash != fixed<Hash>(k.substr(1)))
                    throw Missing("damaged header during pruning");
                after.assign(reinterpret_cast<const char *>(k.data()), k.size());
                if (h.number >= int64_t(next))
                    roots.push_back(h.state_root);
                ++count;
            }
            check(sqlite3_reset(headers.get()));
            for (const auto &root : roots)
                visit(visit, rlp::encode(root), Role::State, 0);
            if (count < 128)
                break;
            handoff();
        }
        headers.reset();

        if (yield) {
            // Find obsolete keys in chunks, so the final locked transaction
            // need only touch candidates, not scan every retained state object.
            sql("CREATE TEMP TABLE obsolete(k BLOB PRIMARY KEY) WITHOUT ROWID");
            auto end = prepare("SELECT k FROM kv WHERE k>? AND k<? AND length(k)=33 "
                               "ORDER BY k LIMIT 1 OFFSET 1023");
            auto stage = prepare(
                "INSERT INTO obsolete SELECT k FROM kv WHERE k>? AND k<=? AND length(k)=33 "
                "AND NOT EXISTS (SELECT 1 FROM reachable WHERE h=substr(k,2) AND (? OR role=0))");
            for (char prefix : {'s', 'c'}) {
                std::string lo(1, prefix), upper(1, char(prefix + 1));
                while (lo < upper) {
                    bind(end.get(), 1, lo);
                    bind(end.get(), 2, upper);
                    auto rc = sqlite3_step(end.get());
                    auto hi = upper;
                    if (rc == SQLITE_ROW) {
                        auto k = column(end.get(), 0);
                        hi.assign(reinterpret_cast<const char *>(k.data()), k.size());
                    } else if (rc != SQLITE_DONE)
                        check(rc);
                    check(sqlite3_reset(end.get()));
                    bind(stage.get(), 1, lo);
                    bind(stage.get(), 2, hi);
                    check(sqlite3_bind_int(stage.get(), 3, prefix == 's'));
                    rc = sqlite3_step(stage.get());
                    if (rc != SQLITE_DONE)
                        check(rc);
                    check(sqlite3_reset(stage.get()));
                    lo = std::move(hi);
                    handoff();
                }
            }
        }

        // New blocks can reuse an old unreachable subtree, even if they do
        // not write it. Re-mark roots from every interleaved save, including
        // noncanonical blocks. No lock handoff follows the last such mark.
        while (!arrivals.empty()) {
            auto id = arrivals.back();
            arrivals.pop_back();
            if (has(id)) {
                auto h = header(id);
                if (h.number >= int64_t(next))
                    visit(visit, rlp::encode(h.state_root), Role::State, 0);
            }
        }
        mark.reset();
        if (yield) {
            sql("DELETE FROM kv WHERE k IN (SELECT k FROM obsolete WHERE k>=x'73' "
                "AND NOT EXISTS (SELECT 1 FROM reachable WHERE h=substr(k,2)))");
            removed = sqlite3_changes64(db);
            sql("DELETE FROM kv WHERE k IN (SELECT k FROM obsolete WHERE k<x'64' "
                "AND NOT EXISTS (SELECT 1 FROM reachable WHERE h=substr(k,2) AND role=0))");
            sql("DROP TABLE obsolete");
        } else {
            sql("DELETE FROM kv WHERE k>=x'73' AND k<x'74' AND length(k)=33 AND NOT EXISTS "
                "(SELECT 1 FROM reachable WHERE h=substr(k,2))");
            removed = sqlite3_changes64(db);
            sql("DELETE FROM kv WHERE k>=x'63' AND k<x'64' AND length(k)=33 AND NOT EXISTS "
                "(SELECT 1 FROM reachable WHERE h=substr(k,2) AND role=0)");
        }
        sql("DROP TABLE reachable");
        // An interrupted Snap replay cannot resume after pruning its base.
        if (get("snap-replay") || get("snap-base"))
            clear_snapshot_replay();
        put("pruned", rlp::encode(next));
        sql("COMMIT");
    } catch (...) {
        if (!sqlite3_get_autocommit(db))
            sql("ROLLBACK");
        sql("DROP TABLE IF EXISTS temp.reachable; DROP TABLE IF EXISTS temp.obsolete");
        throw;
    }
    state_floor = int64_t(next);
    return Json{{"oldestBlock", qty(next)}, {"removed", qty(removed)}};
}

Json Node::prune_status() {
    const auto floor = uint64_t(db.state_floor);
    const auto target = retain_states ? std::max(floor, db.prune_target(retain_states)) : floor;
    return Json{{"mode", prune_interval  ? "automatic"
                         : retain_states ? "manual"
                                         : "archive"},
                {"retainStates", qty(retain_states)},
                {"interval", qty(prune_interval)},
                {"oldestBlock", qty(floor)},
                {"targetBlock", qty(target)},
                {"running", pruning},
                {"syncing", sync_target() != Hash{}},
                {"runs", qty(prune_runs)},
                {"failures", qty(prune_failures)},
                {"removed", qty(prune_removed)},
                {"lastError", prune_error.empty() ? Json(nullptr) : Json(prune_error)}};
}

void Node::run_pruner(std::mutex &lock, std::condition_variable_any &ready, std::stop_token stop) {
    using namespace std::chrono_literals;
    if (!prune_interval || !retain_states)
        return;
    std::unique_lock guard(lock);
    auto due = [&] {
        if (sync_target() != Hash{})
            return false;
        auto target = db.prune_target(retain_states);
        auto floor = uint64_t(db.state_floor);
        return target > floor && target - floor >= prune_interval;
    };
    while (!stop.stop_requested()) {
        try {
            if (!ready.wait(guard, stop, due) || stop.stop_requested())
                return;
            pruning = true;
            const auto result = db.prune(retain_states, [&] {
                ready.wait_for(guard, stop, 1ms, [] { return false; });
                if (stop.stop_requested() || sync_target() != Hash{})
                    throw PruneInterrupted{};
            });
            ++prune_runs;
            prune_removed += u64(result.at("removed"));
            prune_error.clear();
            pruning = false;
        } catch (const PruneInterrupted &) {
            pruning = false;
        } catch (const std::exception &e) {
            pruning = false;
            ++prune_failures;
            prune_error = e.what();
            std::cerr << "automatic state pruning: " << prune_error << '\n';
            ready.wait_for(guard, stop, 5s, [] { return false; });
        }
    }
}
} // namespace eth
