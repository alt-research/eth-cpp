#!/usr/bin/env python3
"""Copy an offline mainnet history archive into the indexed SQLite layout."""
import argparse
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time


OLD = 'CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID'
NEW = 'CREATE TABLE kv(k BLOB PRIMARY KEY NOT NULL, v BLOB NOT NULL)'
POOL = 'CREATE TABLE pending_tx(seq INTEGER PRIMARY KEY,id BLOB UNIQUE NOT NULL,raw BLOB NOT NULL)'


def snapshot(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('expected a regular source chain.sqlite')
    for suffix in ('-wal', '-journal'):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError('stop the source client cleanly before copying (nonempty WAL or journal)')
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def status(args, directory, deadline):
    result = subprocess.run([args.client, 'history', '--genesis', args.genesis,
                             '--data', directory, '--status'], capture_output=True,
                            timeout=max(0, deadline - time.monotonic()), text=True)
    if result.returncode:
        raise ValueError(f'archive validation failed: {result.stderr.strip()}')
    info = json.loads(result.stdout)
    if set(info) != {'number', 'hash', 'totalDifficulty', 'stateRoot'}:
        raise ValueError('unexpected archive status')
    return info


def check_integrity(db, schema):
    if db.execute(f'PRAGMA {schema}.integrity_check').fetchall() != [('ok',)]:
        raise ValueError(f'{schema} SQLite integrity check failed')


def verify_rows(db, table, key, differences):
    count, = db.execute(f'SELECT count(*) FROM src.{table}').fetchone()
    total, = db.execute(f'SELECT count(*) FROM main.{table}').fetchone()
    # The primary keys are unique and non-null. Equal counts and a matching
    # target for each source key prove equality without a temporary sort.
    q = (f'SELECT 1 FROM src.{table} a LEFT JOIN main.{table} b ON a.{key}=b.{key} '
         f'WHERE b.{key} IS NULL OR {differences} LIMIT 1')
    if total != count or db.execute(q).fetchone():
        raise ValueError(f'{table} copy differs from source')
    return count


def copy_archive(args, src, stage, limit, deadline):
    target = stage / 'chain.sqlite'
    with closing(sqlite3.connect(target.as_uri(), uri=True, timeout=1)) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 50000)
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA cache_size=-32768')
        page, = db.execute('PRAGMA page_size').fetchone()
        db.execute(f'PRAGMA max_page_count={limit // page}')
        db.execute('ATTACH DATABASE ? AS src', (src.as_uri() + '?mode=ro',))
        db.execute('PRAGMA src.cache_size=-32768')
        db.execute('BEGIN')
        # Refuse unrecognized tables, triggers and indexes instead of dropping
        # metadata or accidentally repacking a different kind of database.
        schema = {row[0] for row in db.execute(
            'SELECT sql FROM src.sqlite_master WHERE sql IS NOT NULL')}
        if schema != {OLD, POOL}:
            raise ValueError('expected a legacy history database with kv WITHOUT ROWID and pending_tx')
        head = status(args, src.parent, deadline)
        check_integrity(db, 'src')
        db.execute(NEW)
        db.execute(POOL)
        db.execute('INSERT INTO main.kv SELECT k,v FROM src.kv ORDER BY k')
        db.execute('INSERT INTO main.pending_tx SELECT seq,id,raw FROM src.pending_tx ORDER BY seq')
        db.commit()
        db.execute('BEGIN')
        check_integrity(db, 'main')
        kv = verify_rows(db, 'kv', 'k', 'a.v IS NOT b.v')
        pending = verify_rows(db, 'pending_tx', 'seq', 'a.id IS NOT b.id OR a.raw IS NOT b.raw')
    if status(args, stage, deadline) != head:
        raise ValueError('destination head differs from source')
    return dict(head=head, kvRows=kv, pendingRows=pending, bytes=target.stat().st_size)


def repack(args):
    start = time.monotonic()
    src = args.source.resolve(strict=True) / 'chain.sqlite'
    output = args.output.parent.resolve(strict=True) / args.output.name
    if src.parent in output.parents:
        raise ValueError('output must be outside the source archive')
    if output.exists() or output.is_symlink():
        raise ValueError('output already exists')
    original = snapshot(src)
    limit = original[2] * 3 // 2 + (32 << 20)
    if shutil.disk_usage(output.parent).free < limit:
        raise ValueError(f'need at least {limit} free bytes to stage the copy')
    output.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=output) as temp:
            stage = Path(temp)
            report = copy_archive(args, src, stage, limit, start + args.timeout)
            if snapshot(src) != original:
                raise ValueError('source database changed during conversion')
            # Link the closed, verified file without replacing any existing path.
            os.link(stage / 'chain.sqlite', output / 'chain.sqlite')
    except BaseException:
        with suppress(OSError):
            output.rmdir()
        raise
    return dict(report, sourceBytes=original[2], seconds=round(time.monotonic() - start, 3))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path)
    parser.add_argument('--genesis', required=True, type=Path)
    parser.add_argument('--source', required=True, type=Path, help='offline legacy archive directory')
    parser.add_argument('--output', required=True, type=Path, help='new directory, parent must exist')
    parser.add_argument('--timeout', type=int, default=3600, help='time budget in seconds')
    options = parser.parse_args()
    if options.timeout < 1:
        parser.error('--timeout must be positive')
    try:
        options.client = options.client.resolve(strict=True)
        print(json.dumps(repack(options), indent=2))
    except (ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        raise SystemExit(f'history conversion failed: {error}') from None
