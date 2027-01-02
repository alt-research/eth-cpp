#include "wal_vfs.hpp"
#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstdio>
#include <bit>
#include <cstdint>
#include <cstring>
#include <limits>
#include <new>
#include <utility>

namespace eth {
#if defined(SQLITE_FCNTL_JOURNAL_POINTER) && defined(SQLITE_FCNTL_LOCKSTATE) && !defined(SQLITE_OMIT_WAL)
namespace {
using File = sqlite3_file;
using Vfs = sqlite3_vfs;
using Offset = sqlite3_int64;
using Byte = unsigned char;
constexpr int walHeader = 32;
constexpr int frameHeader = 24;
constexpr int pageSize = 2048;
constexpr int frameSize = frameHeader + pageSize;
constexpr int capacity = 31 * frameSize; // Stay below 64 KiB per active writer.

uint32_t big32(const Byte *p) {
    return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | p[3];
}

// A reopened WAL may use a different page size. Only start grouping after
// observing SQLite itself write a complete header for this WAL generation.
bool valid_header(const Byte *p) {
    const auto magic = big32(p);
    if ((magic & ~1u) != 0x377f0682u || big32(p + 4) != 3007000 || big32(p + 8) != pageSize)
        return false;
    // The low magic bit selects checksum word order. Stored sums are big-endian.
    auto word = [magic](const Byte *q) {
        const auto n = big32(q);
        return (magic & 1) ? n : std::byteswap(n);
    };
    uint32_t a = 0, b = 0;
    for (int i = 0; i < 24; i += 8) {
        a += word(p + i) + b;
        b += word(p + i + 4) + a;
    }
    return a == big32(p + 24) && b == big32(p + 28);
}

struct Wal;
struct Commit {
    Wal *file;
    int error = SQLITE_OK;
};

struct Wal {
    File file{};
    sqlite3_io_methods io{};
    File *inner{};
    Commit *active{};
    Byte *data{};
    Byte salts[8]{};
    bool enabled{};
    Offset begin{};
    using Clock = std::chrono::steady_clock;
    static constexpr bool experiment = true;
    bool measure = std::getenv("ETHCPP_WAL_STUDY") != nullptr;
    bool attempted{};
    int hinted = -1, syncs{};
    long long syncNs{}, sizeNs{};
    int maybe_preallocate() {
        if (!experiment || !measure || attempted || !inner->pMethods->xFileControl)
            return SQLITE_OK;
        attempted = true;
        // Disposable, fresh disk databases only. Keep all FULL sync barriers.
        const auto start = Clock::now();
        int chunk = 4096;
        Offset size = 8 * 1024 * 1024;
        auto control = inner->pMethods->xFileControl;
        if (int rc = control(inner, SQLITE_FCNTL_CHUNK_SIZE, &chunk); rc != SQLITE_OK)
            return rc;
        hinted = control(inner, SQLITE_FCNTL_SIZE_HINT, &size);
        chunk = 0;
        int reset = control(inner, SQLITE_FCNTL_CHUNK_SIZE, &chunk);
        sizeNs = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
        return hinted != SQLITE_OK ? hinted : reset;
    }
    int used{};
    int error{};

    static Wal &get(File *file) { return *reinterpret_cast<Wal *>(file); }

    // SQLite already saw success for buffered frames. Fail closed if their
    // deferred write fails, even on a callback that cannot report an error.
    // Pass direct I/O results back to SQLite for its own recovery policy.
    int drain() {
        if (!used)
            return SQLITE_OK;
        const int n = std::exchange(used, 0);
        error = inner->pMethods->xWrite(inner, data, n, begin);
        return error;
    }
    static int write(File *file, const void *buf, int n, Offset offset) {
        auto &w = get(file);
        if (w.error)
            return w.error;
        const auto *p = static_cast<const Byte *>(buf);
        if (offset < walHeader) {
            w.enabled = false;
            if (const int rc = w.drain())
                return rc;
            const int rc = w.inner->pMethods->xWrite(w.inner, buf, n, offset);
            if (!rc && offset == 0 && n == walHeader && valid_header(p)) {
                std::memcpy(w.salts, p + 16, sizeof(w.salts));
                w.enabled = true;
            }
            return rc;
        }
        if (!w.active || !w.enabled)
            return w.inner->pMethods->xWrite(w.inner, buf, n, offset);

        // A frame's second word is the post-commit database size, zero
        // only for non-commit frames. A commit header and its data always
        // reach Unix directly, after all preceding frames have drained.
        const bool header = n == frameHeader && (offset - walHeader) % frameSize == 0 &&
                            offset <= std::numeric_limits<Offset>::max() - frameSize &&
                            big32(p) != 0 && big32(p + 4) == 0 &&
                            std::memcmp(p + 8, w.salts, sizeof(w.salts)) == 0;
        const bool adjacent = w.used && offset == w.begin + w.used;
        const bool waiting = w.used % frameSize == frameHeader;
        const bool body = adjacent && waiting && n == pageSize;
        if (!body && !(header && adjacent && !waiting && w.used <= capacity - frameSize)) {
            if (const int rc = w.drain())
                return rc;
            if (!header)
                return w.inner->pMethods->xWrite(w.inner, buf, n, offset);
            w.begin = offset;
        }
        std::memcpy(w.data + w.used, p, n);
        w.used += n;
        return SQLITE_OK;
    }
    static int sync(File *file, int flags) {
        auto &w = get(file);
        if (w.error || w.drain())
            return w.error;
        if (!w.measure)
            return w.inner->pMethods->xSync(w.inner, flags);
        auto start = Clock::now();
        int rc = w.inner->pMethods->xSync(w.inner, flags);
        w.syncNs += std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
        ++w.syncs;
        return rc;
    }
    static int truncate(File *file, Offset size) {
        auto &w = get(file);
        if (w.error || w.drain())
            return w.error;
        if (size < walHeader)
            w.enabled = false;
        // A trim to journal_size_limit may be best effort after commit.
        return w.inner->pMethods->xTruncate(w.inner, size);
    }
    static int close(File *file) {
        auto &w = get(file);
        w.drain();
        const int rc = w.inner->pMethods->xClose(w.inner);
        if (w.active) {
            w.active->error = w.error;
            w.active->file = nullptr;
        }
        if (w.measure && w.syncs)
            std::fprintf(stderr, "wal-study candidate=%d hint=%d size_ns=%lld syncs=%d sync_ns=%lld\n",
                         int(experiment), w.hinted, w.sizeNs, w.syncs, w.syncNs);
        sqlite3_free(w.data);
        sqlite3_free(w.inner);
        file->pMethods = nullptr;
        return w.error ? w.error : rc;
    }

    // Even on a drain error, release resources and honor barriers. Methods
    // without a status return leave the failure latched for the next write,
    // sync or the enclosing commit. Keep optional methods null if absent.
    enum class Mode { Normal, Cleanup, NoStatus };
    template <auto member, Mode mode = Mode::Normal> void forward() {
        if (inner->pMethods->*member) {
            io.*member = [](File *file, auto... args) {
                auto &w = get(file);
                const int rc = w.drain();
                auto fn = w.inner->pMethods->*member;
                if constexpr (mode == Mode::NoStatus) {
                    return fn(w.inner, args...);
                } else {
                    if (rc && mode != Mode::Cleanup)
                        return rc;
                    const int result = fn(w.inner, args...);
                    return rc ? rc : result;
                }
            };
        }
    }
    void install() {
        using Io = sqlite3_io_methods;
        io.iVersion = inner->pMethods->iVersion;
        io.xClose = close;
        forward<&Io::xRead>();
        io.xWrite = write;
        io.xTruncate = truncate;
        io.xSync = sync;
        forward<&Io::xFileSize>();
        forward<&Io::xLock>();
        forward<&Io::xUnlock, Mode::Cleanup>();
        forward<&Io::xCheckReservedLock>();
        forward<&Io::xFileControl>();
        forward<&Io::xSectorSize, Mode::NoStatus>();
        forward<&Io::xDeviceCharacteristics, Mode::NoStatus>();
        if (io.iVersion >= 2) {
            forward<&Io::xShmMap>();
            forward<&Io::xShmLock>();
            forward<&Io::xShmBarrier, Mode::NoStatus>();
            forward<&Io::xShmUnmap, Mode::Cleanup>();
        }
        if (io.iVersion >= 3) {
            forward<&Io::xFetch>();
            forward<&Io::xUnfetch, Mode::Cleanup>();
        }
        file.pMethods = &io;
    }
};

int open_file(Vfs *vfs, const char *name, File *out, int flags, int *actual) {
    auto *base = static_cast<Vfs *>(vfs->pAppData);
    // Main DBs, temporary files and rollback journals retain the Unix
    // handle and its exact method table, including all locking behavior.
    if (!(flags & SQLITE_OPEN_WAL))
        return base->xOpen(base, name, out, flags, actual);
    auto *w = new (out) Wal{};
    w->inner = static_cast<File *>(sqlite3_malloc(base->szOsFile));
    if (!w->inner)
        return SQLITE_NOMEM;
    std::memset(w->inner, 0, base->szOsFile);
    const int rc = base->xOpen(base, name, w->inner, flags, actual);
    const auto *ops = w->inner->pMethods;
    if (rc != SQLITE_OK || !ops || ops->iVersion < 1 || ops->iVersion > 3) {
        if (ops)
            ops->xClose(w->inner);
        sqlite3_free(w->inner);
        return rc ? rc : SQLITE_CANTOPEN;
    }
    w->install();
    return SQLITE_OK;
}

struct Registration {
    Vfs vfs{};
    Vfs *base{};
    static constexpr char name[] = "eth-cpp-live-wal";

    template <auto member> void forward() {
        if (base->*member) {
            vfs.*member = [](Vfs *v, auto... args) {
                auto *parent = static_cast<Vfs *>(v->pAppData);
                return (parent->*member)(parent, args...);
            };
        }
    }
    Registration() {
        auto *parent = sqlite3_vfs_find(nullptr);
        if (!parent || !parent->zName || std::strcmp(parent->zName, "unix") != 0 ||
            parent->iVersion < 1 || parent->iVersion > 3 || sqlite3_vfs_find(name))
            return;
        base = parent;
        vfs.iVersion = base->iVersion;
        vfs.szOsFile = std::max(base->szOsFile, int(sizeof(Wal)));
        vfs.mxPathname = base->mxPathname;
        vfs.zName = name;
        vfs.pAppData = base;
        vfs.xOpen = open_file;
        forward<&Vfs::xDelete>();
        forward<&Vfs::xAccess>();
        forward<&Vfs::xFullPathname>();
        forward<&Vfs::xDlOpen>();
        forward<&Vfs::xDlError>();
        forward<&Vfs::xDlSym>();
        forward<&Vfs::xDlClose>();
        forward<&Vfs::xRandomness>();
        forward<&Vfs::xSleep>();
        forward<&Vfs::xCurrentTime>();
        forward<&Vfs::xGetLastError>();
        if (vfs.iVersion >= 2)
            forward<&Vfs::xCurrentTimeInt64>();
        if (vfs.iVersion >= 3) {
            forward<&Vfs::xSetSystemCall>();
            forward<&Vfs::xGetSystemCall>();
            forward<&Vfs::xNextSystemCall>();
        }
        if (sqlite3_vfs_register(&vfs, 0) != SQLITE_OK)
            base = nullptr;
    }
};

int step_locked(sqlite3 *db, sqlite3_stmt *commit) {
    int lock = SQLITE_LOCK_NONE;
    File *journal = nullptr;
    if (sqlite3_file_control(db, "main", SQLITE_FCNTL_LOCKSTATE, &lock) != SQLITE_OK ||
        lock != SQLITE_LOCK_EXCLUSIVE ||
        sqlite3_file_control(db, "main", SQLITE_FCNTL_JOURNAL_POINTER, &journal) != SQLITE_OK ||
        !journal || !journal->pMethods || journal->pMethods->xWrite != Wal::write)
        return sqlite3_step(commit);

    auto &w = Wal::get(journal);
    if (w.error)
        return w.error;
    if (w.active)
        return SQLITE_MISUSE;
    if (!w.data)
        w.data = static_cast<Byte *>(sqlite3_malloc(capacity));
    if (!w.data)
        return sqlite3_step(commit);

    // Never retain a spill across SQL calls, even if a failed COMMIT leaves
    // the transaction open for retry. xClose can invalidate the journal
    // during sqlite3_step and clears scope.file before the handle goes away.
    if (int rc = w.maybe_preallocate(); rc != SQLITE_OK)
        return rc;
    Commit scope{&w};
    w.active = &scope;
    const int rc = sqlite3_step(commit);
    if (auto *file = scope.file) {
        file->active = nullptr;
        file->drain();
        scope.error = file->error;
    }
    return scope.error ? scope.error : rc;
}
} // namespace

const char *live_wal_vfs() {
    static Registration registration;
    if (registration.base && registration.base == sqlite3_vfs_find(nullptr) &&
        sqlite3_vfs_find(Registration::name) == &registration.vfs)
        return Registration::name;
    return nullptr;
}

int live_wal_commit(sqlite3 *db, sqlite3_stmt *commit) {
    // Serialize lookup, use and release just as a single sqlite3_step call.
    // In multi-thread mode SQLite requires the caller to own the connection.
    auto *mutex = sqlite3_db_mutex(db);
    sqlite3_mutex_enter(mutex);
    const int rc = step_locked(db, commit);
    sqlite3_mutex_leave(mutex);
    return rc;
}
#else
const char *live_wal_vfs() {
    return nullptr;
}
int live_wal_commit(sqlite3 *, sqlite3_stmt *commit) {
    return sqlite3_step(commit);
}
#endif
} // namespace eth
