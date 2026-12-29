"""Test offline Orbit state reuse across commit, corruption and rollback boundaries."""
import argparse
from contextlib import closing
import itertools
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile


HEAD = '0x4fae5fc335e0d6e216a81228fd1c0a49206de083b19f5d8aed7971c4d2ef6443'


def test(args, root):
    def sync(database, interval, height=33, target=HEAD, error=None):
        result = subprocess.run([args.client, 'sync', '--genesis', args.genesis,
                                 '--cache', args.cache, '--db', database,
                                 '--height', str(height), '--hash', target, '--jobs', '4',
                                 '--commit-interval', str(interval)],
                                text=True, capture_output=True, timeout=90)
        if error:
            assert result.returncode and error in result.stderr, result.stderr
        else:
            assert not result.returncode, result.stderr
        return result.stdout.splitlines()

    single, grouped = root / 'single.sqlite', root / 'grouped.sqlite'
    rows = sync(single, 1)
    assert [int(line.split()[0]) for line in rows] == list(range(1, 34))
    assert rows[-1].split()[1] == HEAD
    assert sync(grouped, 8, 1, rows[0].split()[1]) == rows[:1]

    # Corrupt the state root written at the end of the first eight-block
    # group. Block 10 must fetch and authenticate its parent from disk.
    state = b's' + bytes.fromhex(rows[8].split()[4][2:])
    with closing(sqlite3.connect(single)) as db:
        correct, = db.execute('SELECT v FROM kv WHERE k=?', [state]).fetchone()
    with closing(sqlite3.connect(grouped)) as db:
        db.execute(f"""CREATE TRIGGER damage AFTER INSERT ON kv WHEN NEW.k=x'{state.hex()}'
                       BEGIN UPDATE kv SET v=x'c0' WHERE k=NEW.k; END""")
        db.commit()
    assert sync(grouped, 8, error='corrupt object') == rows[1:9]

    # Abort the next publication after several blocks have reused uncommitted
    # objects. No data from those blocks may survive the failed transaction.
    header = b'h' + bytes.fromhex(rows[16].split()[1][2:])
    with closing(sqlite3.connect(grouped)) as db:
        db.execute('DROP TRIGGER damage')
        db.execute('UPDATE kv SET v=? WHERE k=?', (correct, state))
        db.execute(f"""CREATE TRIGGER stop BEFORE INSERT ON kv WHEN NEW.k=x'{header.hex()}'
                       BEGIN SELECT RAISE(ABORT, 'test group rollback'); END""")
        db.commit()
        before = db.execute('SELECT k,v FROM kv ORDER BY k').fetchall()
    assert sync(grouped, 8, error='test group rollback') == []
    with closing(sqlite3.connect(grouped)) as db:
        assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == before
        db.execute('DROP TRIGGER stop')
        db.commit()
    assert sync(grouped, 8) == rows[9:]

    query = 'SELECT k,v FROM kv ORDER BY k'
    with closing(sqlite3.connect(single)) as a, closing(sqlite3.connect(grouped)) as b:
        for count, (x, y) in enumerate(itertools.zip_longest(a.execute(query), b.execute(query)), 1):
            assert x == y, count
    print('Orbit single and grouped imports matched after corruption, rollback and restart,', count, 'rows')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path)
    parser.add_argument('--genesis', required=True, type=Path)
    parser.add_argument('--cache', required=True, type=Path)
    options = parser.parse_args()
    os.environ['ETHCPP_NATIVE_BOGOTA'] = '1'
    with tempfile.TemporaryDirectory() as folder:
        test(options, Path(folder))
