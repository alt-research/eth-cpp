#include "wal_vfs.hpp"
#include <sqlite3.h>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <sys/wait.h>
#include <unistd.h>

namespace {
namespace fs = std::filesystem;

void check(bool ok, const char *message) {
    if (!ok)
        throw std::runtime_error(message);
}

struct Connection {
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db{nullptr, sqlite3_close};

    Connection(const fs::path &path, const char *vfs) {
        sqlite3 *raw = nullptr;
        int rc = sqlite3_open_v2(path.c_str(), &raw, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, vfs);
        db.reset(raw);
        check(rc == SQLITE_OK, "open SQLite database");
        sqlite3_extended_result_codes(raw, 1);
    }

    void exec(const char *sql) {
        if (sqlite3_exec(db.get(), sql, nullptr, nullptr, nullptr) != SQLITE_OK)
            throw std::runtime_error(std::string(sql) + ": " + sqlite3_errmsg(db.get()));
    }

    std::string scalar(const char *sql) {
        sqlite3_stmt *raw = nullptr;
        int rc = sqlite3_prepare_v2(db.get(), sql, -1, &raw, nullptr);
        std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> stmt(raw, sqlite3_finalize);
        check(rc == SQLITE_OK && sqlite3_step(raw) == SQLITE_ROW, sql);
        const auto *value = sqlite3_column_text(raw, 0);
        check(value != nullptr, sql);
        return reinterpret_cast<const char *>(value);
    }

    void setup(int page_size = 2048) {
        exec(page_size == 2048 ? "PRAGMA page_size=2048" : "PRAGMA page_size=4096");
        check(scalar("PRAGMA journal_mode=WAL") == "wal", "enable WAL");
        exec("PRAGMA synchronous=FULL; PRAGMA wal_autocheckpoint=0;"
             "CREATE TABLE kv(k INTEGER PRIMARY KEY, v BLOB NOT NULL)");
    }

    int commit() {
        sqlite3_stmt *raw = nullptr;
        check(sqlite3_prepare_v2(db.get(), "COMMIT", -1, &raw, nullptr) == SQLITE_OK,
              "prepare COMMIT");
        std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> stmt(raw, sqlite3_finalize);
        return eth::live_wal_commit(db.get(), stmt.get());
    }

    void verify() {
        check(scalar("PRAGMA integrity_check") == "ok", "SQLite integrity check");
        check(scalar("SELECT count(*) FROM kv") == "256", "unexpected row count");
        check(scalar("SELECT count(*) FROM kv WHERE k BETWEEN 1 AND 256 AND v=zeroblob(1200+k)")
                  == "256",
              "incorrect recovered values");
    }
};

constexpr auto insert_rows =
    "WITH RECURSIVE keys(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM keys WHERE n<256)"
    " INSERT INTO kv SELECT n,zeroblob(1200+n) FROM keys";

void spill(Connection &writer, const fs::path &path) {
    const auto wal = path.string() + "-wal";
    const auto before = fs::file_size(wal);
    writer.exec("PRAGMA cache_size=5; PRAGMA cache_spill=ON; BEGIN IMMEDIATE;"
                "UPDATE kv SET v=zeroblob(1500)");
    check(fs::file_size(wal) > before, "expected uncommitted WAL spill");
    check(writer.scalar("SELECT count(*) FROM kv WHERE v=zeroblob(1500)") == "256",
          "writer cannot read spilled frames");
}

void snapshots(const fs::path &path, const char *vfs, int page_size) {
    // A legacy database can predate both this VFS and the 2 KiB page policy.
    Connection reader(path, nullptr);
    reader.setup(page_size);
    Connection writer(path, vfs);
    check(writer.scalar("PRAGMA page_size") == std::to_string(page_size), "changed page size");
    writer.exec("PRAGMA wal_autocheckpoint=0; PRAGMA synchronous=FULL");
    reader.exec("BEGIN");
    check(reader.scalar("SELECT count(*) FROM kv") == "0", "initial snapshot");
    writer.exec(insert_rows);
    check(reader.scalar("SELECT count(*) FROM kv") == "0", "reader snapshot changed");
    reader.exec("COMMIT");
    reader.verify();
    spill(writer, path);
    reader.verify();
    writer.exec("ROLLBACK");
    writer.verify();
    // Reuse the rolled-back offsets and then restart the WAL with fresh salts.
    writer.exec("UPDATE kv SET v=zeroblob(1500)");
    check(reader.scalar("SELECT count(*) FROM kv WHERE v=zeroblob(1500)") == "256",
          "reader missed new commit");
    check(writer.scalar("PRAGMA wal_checkpoint(TRUNCATE)") == "0", "checkpoint busy");
    check(fs::file_size(path.string() + "-wal") == 0, "WAL not truncated");
    writer.exec("UPDATE kv SET v=zeroblob(1200+k)");
    reader.verify();
}

// Single-threaded, one WAL handle. Intercept the real Unix VFS below the
// batching layer so that SQLite still supplies genuine frame checksums.
struct WriteFault {
    static inline decltype(sqlite3_vfs::xOpen) open;
    static inline decltype(sqlite3_io_methods::xWrite) write;
    static inline decltype(sqlite3_io_methods::xTruncate) truncate;
    static inline sqlite3_io_methods methods;
    static inline bool armed = false, fired = false;
    static inline bool fail_shrink = false;
    static inline int groups = 0;
    sqlite3_vfs *parent = sqlite3_vfs_find(nullptr);

    WriteFault() {
        open = parent->xOpen;
        parent->xOpen = [](sqlite3_vfs *v, const char *name, sqlite3_file *file, int flags, int *out) {
            const int rc = open(v, name, file, flags, out);
            if (rc == SQLITE_OK && (flags & SQLITE_OPEN_WAL)) {
                methods = *file->pMethods;
                write = methods.xWrite;
                truncate = methods.xTruncate;
                methods.xTruncate = [](sqlite3_file *f, sqlite3_int64 size) {
                    if (fail_shrink && size == 32768) {
                        fail_shrink = false;
                        return SQLITE_IOERR_TRUNCATE;
                    }
                    return truncate(f, size);
                };
                methods.xWrite = [](sqlite3_file *f, const void *data, int n, sqlite3_int64 offset) {
                    if ((n >= 2072 && n % 2072 == 0) || (n >= 4120 && n % 4120 == 0)) {
                        ++groups;
                        if (armed) {
                            fired = true;
                            armed = false;
                            return SQLITE_IOERR_WRITE;
                        }
                    }
                    return write(f, data, n, offset);
                };
                file->pMethods = &methods;
            }
            return rc;
        };
    }
    ~WriteFault() { parent->xOpen = open; }
};

enum class Mode { shared, legacy, ordinary, batched, failure };

void commit_case(const fs::path &path, const char *vfs, Mode mode) {
    {
        WriteFault fault;
        Connection writer(path, vfs);
        if (mode != Mode::shared)
            writer.exec("PRAGMA locking_mode=EXCLUSIVE");
        writer.setup(mode == Mode::legacy ? 4096 : 2048);
        check(writer.scalar("PRAGMA wal_checkpoint(TRUNCATE)") == "0", "reset WAL");
        writer.exec("PRAGMA cache_size=-8192; PRAGMA cache_spill=OFF; BEGIN IMMEDIATE");
        writer.exec(insert_rows);
        WriteFault::groups = 0;
        WriteFault::armed = mode == Mode::failure;
        WriteFault::fired = false;
        if (mode == Mode::ordinary)
            writer.exec("COMMIT");
        else if (mode == Mode::failure) {
            const int rc = writer.commit();
            check(WriteFault::fired, "did not intercept a batched WAL write");
            check(rc == SQLITE_IOERR_WRITE, "batched write failure did not reach COMMIT");
        } else {
            check(writer.commit() == SQLITE_DONE, "prepared COMMIT failed");
        }
        if (mode == Mode::batched) {
            check(WriteFault::groups > 1, "expected multiple grouped WAL writes");
            WriteFault::groups = 0;
            writer.exec("PRAGMA cache_spill=ON; BEGIN IMMEDIATE; SAVEPOINT nested;"
                        "UPDATE kv SET v=zeroblob(1500)");
            check(sqlite3_db_cacheflush(writer.db.get()) == SQLITE_OK, "flush nested updates");
            check(WriteFault::groups == 0, "batched cache flush outside COMMIT");
            writer.exec("ROLLBACK TO nested; RELEASE nested;"
                        "INSERT INTO kv VALUES(257,zeroblob(1500)); DELETE FROM kv WHERE k=257");
            check(writer.commit() == SQLITE_DONE, "commit after savepoint rollback");
            writer.verify();
        } else if (mode != Mode::failure)
            check(WriteFault::groups == 0, "grouped WAL writes on a pass-through path");
    }
    Connection recovered(path, nullptr);
    if (mode == Mode::failure) {
        check(recovered.scalar("PRAGMA integrity_check") == "ok", "damage after failed commit");
        check(recovered.scalar("SELECT count(*) FROM kv") == "0", "failed commit became visible");
        recovered.exec(insert_rows);
    }
    recovered.verify();
}

// WAL restart may try to reclaim unused space after the new commit has
// reached disk. SQLite ignores failure of this optional journal_size_limit
// shrink. The wrapper must neither report a false failure nor poison reuse.
void optional_shrink(const fs::path &path, const char *vfs, bool exclusive) {
    {
        WriteFault fault;
        Connection writer(path, vfs);
        if (exclusive)
            writer.exec("PRAGMA locking_mode=EXCLUSIVE");
        writer.setup();
        writer.exec(insert_rows);
        writer.exec("PRAGMA journal_size_limit=32768");
        check(writer.scalar("PRAGMA wal_checkpoint(RESTART)") == "0", "restart checkpoint");
        writer.exec("BEGIN IMMEDIATE; UPDATE kv SET v=zeroblob(1300) WHERE k<=4");
        WriteFault::fail_shrink = true;
        const int rc = writer.commit();
        check(!WriteFault::fail_shrink, "optional WAL shrink was not attempted");
        check(rc == SQLITE_DONE, "optional WAL shrink changed COMMIT result");
        check(writer.scalar("SELECT count(*) FROM kv WHERE k<=4 AND v=zeroblob(1300)") == "4",
              "lost committed rows after optional WAL shrink");
        writer.exec("BEGIN IMMEDIATE; UPDATE kv SET v=zeroblob(1200+k) WHERE k<=4");
        check(writer.commit() == SQLITE_DONE, "optional WAL shrink poisoned the next commit");
    }
    Connection(path, nullptr).verify();
}

void crash_recovery(const fs::path &path, const char *vfs) {
    // No connections are live across fork. Skip SQLite cleanup in the child.
    const auto pid = fork();
    check(pid >= 0, "fork");
    if (pid == 0) {
        try {
            Connection writer(path, vfs);
            writer.exec("PRAGMA locking_mode=EXCLUSIVE");
            writer.setup();
            writer.exec("BEGIN IMMEDIATE");
            writer.exec(insert_rows);
            check(writer.commit() == SQLITE_DONE, "commit before abrupt exit");
            spill(writer, path);
            _exit(0);
        } catch (const std::exception &e) {
            std::cerr << e.what() << '\n';
            _exit(1);
        }
    }
    int status = 0;
    check(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0,
          "WAL writer child failed");
    check(fs::file_size(path.string() + "-wal") > 0, "missing WAL after exit");
    Connection(path, nullptr).verify();
}
} // namespace

int main() try {
    auto dir = (fs::temp_directory_path() / "eth-cpp-wal-XXXXXX").string();
    check(mkdtemp(dir.data()) != nullptr, "create test directory");
    struct Cleanup {
        fs::path path;
        ~Cleanup() {
            std::error_code ec;
            fs::remove_all(path, ec);
        }
    } cleanup{dir};
    const auto *vfs = eth::live_wal_vfs();
    if (std::string(sqlite3_vfs_find(nullptr)->zName) != "unix") {
        check(!vfs, "unexpected wrapper on non-Unix VFS");
        return 0;
    }
    check(vfs && sqlite3_vfs_find(vfs) && sqlite3_vfs_find(vfs) != sqlite3_vfs_find(nullptr),
          "missing WAL wrapper");
    snapshots(cleanup.path / "current", vfs, 2048);
    snapshots(cleanup.path / "legacy", vfs, 4096);
    crash_recovery(cleanup.path / "crash", vfs);
    commit_case(cleanup.path / "shared", vfs, Mode::shared);
    commit_case(cleanup.path / "other-size", vfs, Mode::legacy);
    commit_case(cleanup.path / "ordinary", vfs, Mode::ordinary);
    commit_case(cleanup.path / "batched", vfs, Mode::batched);
    commit_case(cleanup.path / "failure", vfs, Mode::failure);
    optional_shrink(cleanup.path / "stock-shrink", nullptr, true);
    optional_shrink(cleanup.path / "shared-shrink", vfs, false);
    optional_shrink(cleanup.path / "exclusive-shrink", vfs, true);
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
