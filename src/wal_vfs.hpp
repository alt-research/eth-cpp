#pragma once
#include <sqlite3.h>

namespace eth {
// Private, non-default VFS for the live writer. Null selects ordinary SQLite.
const char *live_wal_vfs();

// Like sqlite3_step for a prepared COMMIT on a FULL synchronous connection.
// Only this call may batch non-commit frames under an exclusive database lock.
int live_wal_commit(sqlite3 *db, sqlite3_stmt *commit);
} // namespace eth
