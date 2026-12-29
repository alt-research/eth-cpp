#include "node.hpp"
#include "trie_node.hpp"
#include <memory>

namespace eth {
namespace {
// Keys, rather than values, distinguish code, account and storage traversal.
// Identical bytes can have more than one interpretation in a shared store.
enum class Role : int { Code, State, Storage };
using Statement = std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)>;
} // namespace

Json Database::prune(uint64_t retain) {
    require(retain > 0, "invalid state retention");
    const auto head = header(tag("latest"));
    auto finalized = header(tag("finalized"));
    auto next = std::min(uint64_t(finalized.number),
                         uint64_t(head.number) + 1 - std::min(uint64_t(head.number) + 1, retain));
    int64_t removed = 0;
    if (int64_t(next) <= state_floor)
        return Json{{"oldestBlock", qty(state_floor)}, {"removed", "0x0"}};
    // One exclusive transaction. Any missing node, storage error or power
    // failure leaves the old roots and the old retention boundary intact.
    import_group([&] {
        sql("CREATE TEMP TABLE reachable (h BLOB, role INTEGER, PRIMARY KEY(h,role)) WITHOUT ROWID");
        auto prepare = [&](const char *query) {
            sqlite3_stmt *p = nullptr;
            check(sqlite3_prepare_v2(db, query, -1, &p, nullptr));
            return Statement(p, sqlite3_finalize);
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
        // Retain viable branches as well as the canonical chain. The tip can
        // reorg between the last finalized block and the current head.
        auto headers = prepare("SELECT k,v FROM kv WHERE k>=x'68' AND k<x'69' AND length(k)=33");
        for (;;) {
            auto rc = sqlite3_step(headers.get());
            if (rc == SQLITE_DONE)
                break;
            if (rc != SQLITE_ROW)
                check(rc);
            auto row = [&](int col) {
                return View(static_cast<const uint8_t *>(sqlite3_column_blob(headers.get(), col)),
                            size_t(sqlite3_column_bytes(headers.get(), col)));
            };
            auto h = Header::decode(row(1), chain);
            if (h.hash != fixed<Hash>(row(0).substr(1)))
                throw Missing("damaged header during pruning");
            if (h.number >= int64_t(next))
                visit(visit, rlp::encode(h.state_root), Role::State, 0);
        }
        headers.reset();
        mark.reset();
        sql("DELETE FROM kv WHERE k>=x'73' AND k<x'74' AND length(k)=33 AND NOT EXISTS "
            "(SELECT 1 FROM reachable WHERE h=substr(k,2))");
        removed = sqlite3_changes64(db);
        sql("DELETE FROM kv WHERE k>=x'63' AND k<x'64' AND length(k)=33 AND NOT EXISTS "
            "(SELECT 1 FROM reachable WHERE h=substr(k,2) AND role=0)");
        sql("DROP TABLE reachable");
        put("pruned", rlp::encode(next));
    });
    state_floor = int64_t(next);
    return Json{{"oldestBlock", qty(next)}, {"removed", qty(removed)}};
}
} // namespace eth
