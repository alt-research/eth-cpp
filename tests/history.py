"""Persistent mainnet import, interrupted batches, duplicate segments and malformed input."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import select
import signal
import socket
import sqlite3
import subprocess
import tempfile

from frame import rlp
from peer_packets import group


def repack(client, work, genesis):
    source = work / 'db'
    target = work / 'repacked'
    database = source / 'chain.sqlite'

    def convert(spec=genesis, error=None):
        proc = subprocess.run(['python3', 'tools/repack_history.py', client, '--genesis', spec,
                               '--source', source, '--output', target],
                              text=True, capture_output=True, timeout=30)
        if error:
            assert proc.returncode and error in proc.stderr, proc.stderr
            return
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    with closing(sqlite3.connect(database)) as db:
        db.execute('CREATE TABLE extra(k)')
        db.commit()
        convert(error='nonempty WAL')
    convert(error='expected a legacy history database')
    assert not target.exists()
    with closing(sqlite3.connect(database)) as db:
        db.execute('DROP TABLE extra')
        db.commit()
        rows = db.execute('SELECT k,v FROM kv ORDER BY k').fetchall()
    wrong = work / 'wrong.json'
    wrong.write_text(json.dumps(dict(json.loads(genesis.read_text()), nonce='0x43')))
    convert(spec=wrong, error='archive validation failed')
    assert not target.exists()

    original = hashlib.sha256(database.read_bytes()).digest()
    info = convert()
    assert info['head']['number'] == 129 and info['kvRows'] == len(rows) and info['pendingRows'] == 0
    copied = target / 'chain.sqlite'
    checksum = hashlib.sha256(copied.read_bytes()).digest()
    convert(error='output already exists')
    assert hashlib.sha256(database.read_bytes()).digest() == original
    assert hashlib.sha256(copied.read_bytes()).digest() == checksum
    with closing(sqlite3.connect(copied)) as db:
        schema, = db.execute("SELECT sql FROM sqlite_master WHERE name='kv'").fetchone()
        assert 'WITHOUT ROWID' not in schema.upper()
        assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == rows
    return target


def test(client, work, legacy=False):
    database = work / 'db' / 'chain.sqlite'
    if legacy:
        # Preexisting archives keep their original primary-key layout.
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as db:
            db.execute('CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID')
    genesis, segment = work / 'genesis.json', work / 'segment.rlp'
    if not legacy:
        subprocess.run(['python3', 'tools/era1.py', '--genesis', genesis, '--chain', segment,
                        '--end', '130'], check=True)
    spec = json.loads(genesis.read_bytes())
    raw = segment.read_bytes()
    rows = []
    while raw:
        width = raw[0] - 0xf7
        assert 1 <= width <= 4
        length = 1 + width + int.from_bytes(raw[1:1+width], 'big')
        rows.append(raw[:length])
        raw = raw[length:]
    assert len(rows) == 130

    def run(chunk, error=None, jobs=4, data=work / 'db', extra=(), progress=None):
        segment.write_bytes(chunk)
        if progress is not None:
            extra = (*extra, '--progress')
        res = subprocess.run([client, 'history', '--genesis', genesis, '--data', data,
                              '--jobs', str(jobs), '--chain', segment, *extra], capture_output=True, text=True,
                             timeout=45)
        updates = [json.loads(line) for line in res.stderr.splitlines() if line.startswith('{')]
        if progress is None:
            assert not updates
        else:
            assert all(item.pop("committed") is True for item in updates)
            progress.extend(updates)
        if error:
            assert res.returncode and error in res.stderr, (error, res.stderr, res.stdout)
            return
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    bad = work / 'invalid-interval'
    for value in ('0', '513', '-1', '3.5', '1x', '4294967297', ''):
        run(rows[0], 'commit interval must be 1..512', data=bad, extra=('--commit-interval', value))
    run(rows[0], 'missing history option value', data=bad, extra=('--commit-interval',))
    run(rows[0], 'duplicate --commit-interval', data=bad, extra=('--commit-interval', '1') * 2)
    for value in ('', '0', '-1', '1x', '16385', '4294967296'):
        run(rows[0], '--cache-mib must be 1..16384', data=bad, extra=('--cache-mib', value))
    run(rows[0], 'missing history option value', data=bad, extra=('--cache-mib',))
    run(rows[0], 'duplicate --cache-mib', data=bad, extra=('--cache-mib', '1') * 2)
    run(rows[0], 'duplicate --progress', data=bad, extra=('--progress',) * 2)
    for value in ('-1', '1.5', '1g', '', '18446744073709551616'):
        run(rows[0], 'invalid --min-free-gib', data=bad, extra=('--min-free-gib', value))
    run(rows[0], 'duplicate --min-free-gib', data=bad, extra=('--min-free-gib', '0') * 2)
    assert not bad.exists()
    space_error = 'GiB free on history volume'
    limit = ('--min-free-gib', '18446744073709551615')
    run(rows[0], space_error, data=bad, extra=limit)
    assert not (bad / 'chain.sqlite').exists()

    for name in ('depositContractAddress', 'withdrawalRequestContractAddress',
                 'consolidationRequestContractAddress'):
        config = dict(spec['config'], **{name: '0x' + 'ab' * 20})
        genesis.write_text(json.dumps(dict(spec, config=config)))
        run(rows[0], 'wrong mainnet request contracts')
    config = dict(spec['config'], heze_time=1900000000)
    genesis.write_text(json.dumps(dict(spec, config=config)))
    run(rows[0], 'invalid mainnet history schedule', data=bad)
    config = dict(spec['config'])
    schedule = config.pop('blobSchedule')
    genesis.write_text(json.dumps(dict(spec, config=config)))
    run(rows[0], 'missing mainnet blob schedule', data=bad)
    for fork in ('cancun', 'prague', 'bpo1', 'bpo2'):
        partial = dict(schedule)
        del partial[fork]
        config['blobSchedule'] = partial
        genesis.write_text(json.dumps(dict(spec, config=config)))
        run(rows[0], 'missing mainnet blob schedule for ' + fork, data=bad)
    assert not (bad / 'chain.sqlite').exists()
    genesis.write_text(json.dumps(dict(spec, nonce='0x43')))
    run(rows[0], 'wrong genesis')
    genesis.write_text(json.dumps(spec))
    run(b'', 'empty history')

    def history(data, *args, error=None):
        cmd = [client, 'history', '--genesis', genesis, '--data', data, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if error:
            assert res.returncode and not res.stdout and error in res.stderr, (error, res)
            return
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    compact = work / 'compact'
    history(work / 'db', '--export-checkpoint', compact, error='requires a mainnet descendant')
    assert not compact.exists()
    run(rows[0][:-1], 'truncated block')
    run(b'\xfb\xff\xff\xff\xff', 'invalid block size')
    run(rows[1], 'wrong parent')
    # A changed seal at the end of a group must prevent the entire group from committing.
    def corrupt_nonce(row):
        assert row.endswith(b'\xc0\xc0')
        return row[:-3] + bytes([row[-3] ^ 1]) + row[-2:]
    run(rows[0]+corrupt_nonce(rows[1]), 'Ethash seal')
    first = run(rows[0], jobs=1, extra=('--min-free-gib', '0', '--cache-mib', '16384'))
    assert first['number'] == first['imported'] == 1
    no_commits = []
    run(rows[1], space_error, extra=limit, progress=no_commits)
    assert not no_commits
    current = json.loads(subprocess.check_output(
        [client, 'history', '--genesis', genesis, '--data', work / 'db', '--status']))
    assert current['number'] == 1 and current['hash'] == first['hash']
    run(corrupt_nonce(rows[0]), 'disagrees with stored chain')
    run(rows[0]+rows[2], 'noncontiguous archive')
    # Abort partway through publishing the next 128 canonical mappings,
    # after all blocks, trie updates and TD records have been written.
    # A restart must see the exact original key/value set.
    with closing(sqlite3.connect(database)) as db:
        schema, = db.execute("SELECT sql FROM sqlite_master WHERE name='kv'").fetchone()
        assert ('WITHOUT ROWID' in schema.upper()) == legacy
        before = db.execute('SELECT k,v FROM kv ORDER BY k').fetchall()
        db.execute("""CREATE TRIGGER abort_publish BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('n64' AS BLOB)
                      BEGIN SELECT RAISE(ABORT,'test publication failure'); END""")
        db.commit()
    invalid_next = b''.join(rows[1:129]) + corrupt_nonce(rows[-1])
    # A failed lookahead cannot mask a failure of the current publication.
    commits = []
    run(invalid_next, 'test publication failure', progress=commits)
    assert not commits
    # In a single wider group, validation of the last seal now comes first.
    wide = ('--commit-interval', '512')
    run(invalid_next, 'Ethash seal', extra=wide)
    run(b''.join(rows[1:]), 'test publication failure', extra=wide)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == before
        db.execute('DROP TRIGGER abort_publish')
        db.commit()
    # Publication visits block 3 before block 2. Preserve block 2's header
    # and ommer list but replace its empty transaction list. The changed
    # block still decodes under its original hash. Publication must compare
    # the stored transaction list with the one executed before indexing it.
    width = rows[1][0] - 0xf7
    header = rows[1][1+width:-2]
    assert group(header, rlp([]), rlp([])) == rows[1]
    changed = group(header, rlp([[]]), rlp([]))
    for mutation, error in ((f"UPDATE kv SET v=x'{changed.hex()}'", 'changed history block'),
                            ('DELETE FROM kv', 'object unavailable in database')):
        with closing(sqlite3.connect(database)) as db:
            db.execute(f"""CREATE TRIGGER change_body AFTER INSERT ON kv
                           WHEN NEW.k=CAST('n2' AS BLOB)
                           BEGIN {mutation} WHERE k=CAST(x'62' || NEW.v AS BLOB); END""")
            db.commit()
        run(b''.join(rows[:3]), error, progress=commits)
        assert not commits
        with closing(sqlite3.connect(database)) as db:
            assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == before
            db.execute('DROP TRIGGER change_body')
            db.commit()
    # Without the publication error the valid group persists. Its invalid
    # successor fails verification and is retried on the next invocation.
    run(invalid_next, 'Ethash seal', progress=commits)
    head = run(rows[128], jobs=1)
    assert head['alreadyPresent'] == 1
    assert len(commits) == 1 and commits[0]['imported'] == 128 and not commits[0]['alreadyPresent']
    for k in ('number', 'hash', 'stateRoot', 'totalDifficulty'):
        assert commits[0][k] == head[k]
    if not legacy:
        # Corrupt the just-written state root at publication of block 129.
        # Block 130 in the same command must reload and verify it from disk.
        damaged = work / 'bad-state'
        run(rows[0], data=damaged)
        root = b's' + bytes.fromhex(head['stateRoot'][2:])
        with closing(sqlite3.connect(damaged / 'chain.sqlite')) as db:
            db.execute(f"""CREATE TRIGGER damage AFTER INSERT ON kv
                           WHEN NEW.k=CAST('n129' AS BLOB)
                           BEGIN UPDATE kv SET v=x'c0' WHERE k=x'{root.hex()}'; END""")
            db.commit()
        run(b''.join(rows[1:]), 'corrupt object', data=damaged)
        with closing(sqlite3.connect(damaged / 'chain.sqlite')) as db:
            assert db.execute('SELECT v FROM kv WHERE k=?', (root,)).fetchone() == (b'\xc0',)
            assert db.execute('SELECT v FROM kv WHERE k=?', (b'n130',)).fetchone() is None
    run(b''.join(rows[1:-1])+rows[-1][:-2], 'truncated block')
    if legacy:
        converted = repack(client, work, genesis)
        resumed = run(b''.join(rows), data=converted)
    last = run(b''.join(rows), progress=commits)
    assert commits[1:] == [last]
    if legacy:
        assert resumed == last
    assert last['number'] == 130 and last['imported'] == 1 and last['alreadyPresent'] == 129, last
    replay = run(b''.join(rows), progress=commits)
    assert len(commits) == 2
    assert replay['alreadyPresent'] == 130 and replay['imported'] == 0
    for field in ('hash', 'totalDifficulty', 'stateRoot'):
        assert replay[field] == last[field]
    status = [client, "history", "--status", "--genesis", genesis, "--data", work / "db"]
    summary = json.loads(subprocess.check_output(status))
    assert summary == {key: last[key] for key in ("hash", "number", "stateRoot", "totalDifficulty")}
    for invalid in (["--chain", "missing"], ["--status"], ["--data", work / "no-archive"],
                    ["--commit-interval", "128"], ["--progress"]):
        assert subprocess.run([*status, *invalid], capture_output=True, timeout=10).returncode
    assert not (work / "no-archive").exists()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        expected = db.execute('SELECT k,v FROM kv ORDER BY k').fetchall()

    def audit(*args, error=None):
        cmd = [client, 'history', '--genesis', genesis, '--data', work / 'db', '--audit', *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if error:
            assert res.returncode and not res.stdout and error in res.stderr, res
            return
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    report = audit('--jobs', '4')
    assert all(report[k] == v for k, v in summary.items())
    assert report['first'] == 1 and report['blocks'] == 130 and report['transactions'] == 0
    assert report['seals'] == 130 + report['ommers'] and report['ommers'] > 0
    assert first['ommers'] + sum(row['ommers'] for row in commits) == report['ommers']
    assert report['sha256OfBlocks'] == '0x' + hashlib.sha256(b''.join(rows)).hexdigest()
    part = audit('--from', '23', '--through', '40', '--jobs', '1')
    assert part['first'] == 23 and part['number'] == 40 and part['blocks'] == 18
    assert part['sha256OfBlocks'] == '0x' + hashlib.sha256(b''.join(rows[22:40])).hexdigest()
    table = dict(expected)
    assert part['parentHash'] == '0x' + table[b'n22'].hex()
    assert part['hash'] == '0x' + table[b'n40'].hex()
    for args in (('--from', '0'), ('--through', '-1'), ('--from', '1', '--from', '2'),
                 ('--from', '9223372036854775808')):
        audit(*args, error='invalid history audit bound')
    audit('--through', '131', error='invalid history audit range')
    audit('--from', '2', '--through', '1', error='invalid history audit range')
    audit('--audit-import', error='requires --chain')
    run(rows[0], 'duplicate --audit-import', data=bad, extra=('--audit-import',) * 2)
    combined = work / 'combined'
    run(b''.join(rows[:22]), data=combined)
    replay = run(b''.join(rows[:40]), data=combined, extra=('--audit-import', '--commit-interval', '7'))
    assert replay['alreadyPresent'] == 22 and replay['imported'] == 18 and replay['audit'] == part
    run(rows[39], 'no new blocks to audit', data=combined, extra=('--audit-import',))
    # Change a receipt on disk during publication. A second read must fail
    # even though the block group itself committed successfully.
    with closing(sqlite3.connect(combined / "chain.sqlite")) as conn, conn:
        conn.execute("""CREATE TRIGGER change_receipt AFTER INSERT ON kv
                        WHEN NEW.k=CAST('n41' AS BLOB)
                        BEGIN UPDATE kv SET v=x'c180' WHERE k=CAST(x'72' || NEW.v AS BLOB); END""")
    progress = []
    run(rows[40], 'stored receipts', data=combined, extra=('--audit-import',), progress=progress)
    assert len(progress) == 1 and progress[0]['number'] == 41
    audit('--status', error='usage')
    audit('--chain', segment, error='usage')
    audit('--commit-interval', '1', error='requires --chain')
    audit('--cache-mib', '128', error='requires --chain')
    audit('--min-free-gib', '0', error='requires --chain')
    run(rows[0], 'audit bounds require --audit', extra=('--through', '1'))

    def audit_state(height, *args, error=None):
        cmd = [client, 'history', '--genesis', genesis, '--data', work / 'db',
               '--audit-state', height, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if error:
            assert res.returncode and not res.stdout and error in res.stderr, res
            return
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    allocation = audit_state('0')
    assert audit_state('0', '--jobs', '4') == allocation
    assert allocation['number'] == 0 and allocation['hash'] == '0x' + table[b'n0'].hex()
    assert allocation['accounts'] == len(spec['alloc']) == 8893
    assert allocation['storageSlots'] == allocation['storageNodes'] == allocation['codeReferences'] == 0
    assert allocation['accountNodes'] == 12356 and allocation['objectBytes'] == 1483023
    assert audit_state('23')['hash'] == '0x' + table[b'n23'].hex()
    tip = audit_state('latest')
    assert audit_state('latest', '--jobs', '64') == tip
    assert audit_state('23', '--jobs', '3') == audit_state('23')
    assert tip == audit_state('130')
    assert all(tip[k] == summary[k] for k in ('number', 'hash', 'stateRoot'))
    assert tip['accounts'] > allocation['accounts']
    for bad_height in ('-1', '-0', '0x1', '1.5', '', '9223372036854775808'):
        audit_state(bad_height, error='invalid state audit height')
    audit_state('131', error='state audit height beyond archive')
    audit_state('0', '--audit-state', 'latest', error='duplicate')
    audit_state('0', '--audit', error='usage')
    audit_state('0', '--status', error='usage')
    audit_state('0', '--chain', segment, error='usage')
    audit_state('0', '--through', '1', error='audit bounds require')

    # The source remains a full archive. The new database requires an
    # independently retained ID even when it contains every early header.
    export = ('--export-checkpoint', compact)
    history(work / 'db', *export, *limit, error=space_error)
    history(work / 'db', *export, '--status', error='usage')
    assert not compact.exists()
    base = history(work / 'db', *export, '--min-free-gib', '0')
    pin = ('--checkpoint-id', base['checkpointId'])
    assert all(base[k] == v for k, v in (tip | summary).items())
    assert (compact / 'chain.sqlite').stat().st_size == base['databaseBytes']
    assert not list(compact.glob('building*'))
    history(work / 'db', *export, error='destination already exists')
    history(work / 'db', '--status', *pin, error='wrong mainnet checkpoint')
    history(compact, '--status', error='requires --checkpoint-id')
    history(compact, '--status', '--checkpoint-id', '0x' + 'aa' * 32, error='wrong mainnet checkpoint')
    history(compact, '--status', '--checkpoint-id', '0x01', error='invalid checkpoint id')
    history(compact, '--status', *pin, *pin, error='duplicate')
    history(compact, '--audit-state', '129', *pin, error='predates mainnet checkpoint')
    history(compact, '--audit', '--from', '130', *pin, error='predates retained')
    assert history(compact, '--audit-state', 'latest', *pin) == tip
    assert history(compact, '--status', *pin) == dict(summary, checkpointId=pin[1], checkpointNumber=130)
    with closing(sqlite3.connect(compact / 'chain.sqlite')) as db:
        checkpoint_rows = db.execute('SELECT k,v FROM kv ORDER BY k').fetchall()
        # SQLite bindings must preserve all bytes, including interior zeros.
        states = {k: v for k, v in checkpoint_rows if len(k) == 33 and k[:1] == b's'}
        assert any(b'\0' in k[1:-1] for k in states)
        assert all(table[k] == v for k, v in states.items())
    run(rows[-1], 'requires --checkpoint-id', data=compact)
    assert run(rows[-1], data=compact, extra=pin)['alreadyPresent'] == 1

    # An overlay imports into its own database and reads missing state
    # from the original archive. Its anchor is identical to a portable
    # checkpoint's, but it must never open as a portable checkpoint.
    layer = work / 'overlay'
    source = ('--state-source', work / 'db')
    anchored = (*pin, *source)
    overlay = ('--export-overlay', layer)
    history(work / 'db', *overlay, *limit, error=space_error)
    history(work / 'db', *overlay, *export, error='one checkpoint destination')
    assert not layer.exists()
    opened = history(work / 'db', *overlay)
    assert opened == dict(summary, checkpointId=pin[1], requiresStateSource=True,
                          databaseBytes=(layer / 'chain.sqlite').stat().st_size)
    history(work / 'db', *overlay, error='destination already exists')
    history(layer, '--status', *pin, error='requires --state-source')
    history(layer, '--status', *source, error='requires --checkpoint-id')
    history(layer, '--status', *pin, '--state-source', layer, error='own source')
    history(layer, '--status', *pin, '--state-source', work / 'absent', error='source missing')
    history(layer, '--status', *anchored, *source, error='one --state-source')
    history(compact, '--status', *anchored, error='requires a history overlay')
    history(layer, *anchored, '--export-overlay', work / 'nested', error='requires a full')
    assert not (work / 'nested').exists()
    assert history(layer, '--status', *anchored) == dict(summary, checkpointId=pin[1],
                                                        checkpointNumber=130, requiresStateSource=True)
    assert history(layer, '--audit-state', 'latest', *anchored) == tip
    root_key = b's' + bytes.fromhex(summary['stateRoot'][2:])
    with closing(sqlite3.connect(layer / 'chain.sqlite')) as db:
        # Corruption in the overlay must never be hidden by the good original.
        assert not db.execute('SELECT 1 FROM kv WHERE k=?', (root_key,)).fetchone()
        db.execute("INSERT INTO kv VALUES(?, x'c0')", (root_key,))
        db.commit()
        history(layer, '--status', *anchored, error='corrupt object')
        db.execute('DELETE FROM kv WHERE k=?', (root_key,))
        db.execute('INSERT INTO kv VALUES(?,?)', (b'history-base', bytes.fromhex(pin[1][2:])))
        db.commit()
        history(layer, '--status', *anchored, error='conflicting history bases')
        db.execute('DELETE FROM kv WHERE k=?', (b'history-base',))
        db.commit()
    assert history(layer, '--audit-state', 'latest', *anchored) == tip
    # The pin authenticates an unextended portable source independently
    # of the full archive. Reusing the same block number is insufficient.
    packed_source = (*pin, '--state-source', compact)
    assert history(layer, '--audit-state', 'latest', *packed_source) == tip
    assert history(layer, '--audit-state', 'latest', '--jobs', '4', *packed_source) == tip
    with closing(sqlite3.connect(layer / 'chain.sqlite')) as db:
        # A damaged descendant in the overlay must shadow the intact base
        # in both state walks, including the one that writes a new export.
        local = {k for k, in db.execute('SELECT k FROM kv')}
        inherited = next(k for k in states if k not in local and k != root_key)
        db.execute("INSERT INTO kv VALUES(?, x'c0')", (inherited,))
        db.commit()
        error = 'corrupt state object 0x' + inherited[1:].hex()
        history(layer, '--audit-state', 'latest', *packed_source, error=error)
        history(layer, '--audit-state', 'latest', '--jobs', '4', *packed_source, error=error)
        bad_export = work / 'bad-overlay-export'
        history(layer, '--export-checkpoint', bad_export, *packed_source, error=error)
        assert not bad_export.exists()
        db.execute('DELETE FROM kv WHERE k=?', (inherited,))
        db.commit()
    assert history(layer, '--audit-state', 'latest', *packed_source) == tip
    history(layer, '--status', '--checkpoint-id', '0x' + 'ab' * 32, '--state-source', compact,
            error='wrong mainnet checkpoint')
    with closing(sqlite3.connect(compact / 'chain.sqlite')) as db:
        assert db.execute('UPDATE kv SET v=zeroblob(32) WHERE k=?',
                          (b'td' + summary['hash'].encode(),)).rowcount == 1
        db.commit()
    history(compact, '--status', *pin, error='damaged mainnet checkpoint')
    history(layer, '--status', *packed_source, error='damaged mainnet checkpoint')

    # Detect internal damage away from both ends of a database whose
    # genesis and durable head still pass --status. Restore every test row.
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == expected
        # The first hashed child of the full branch under the tip is never
        # read by --status or the block audit's root-only check.
        root = table[b's' + bytes.fromhex(tip['stateRoot'][2:])]
        assert root.startswith(b'\xf9\x02\x11\xa0')
        child = b's' + root[4:36]
        assert db.execute('UPDATE kv SET v=? WHERE k=?', (b'\xc0', child)).rowcount == 1
        db.commit()
        assert json.loads(subprocess.check_output(status)) == summary
        assert audit('--from', '130')['hash'] == tip['hash']
        audit_state('latest', error='corrupt state object 0x' + child[1:].hex())
        broken = work / 'broken-export'
        history(work / 'db', '--export-checkpoint', broken, error='corrupt state object')
        assert not broken.exists()
        history(work / 'db', '--export-checkpoint', broken, '--jobs', '8', error='corrupt state object')
        assert not broken.exists()
        db.execute('DELETE FROM kv WHERE k=?', (child,))
        db.commit()
        audit_state('130', error='cannot read state object 0x' + child[1:].hex())
        audit_state('130', '--jobs', '4', error='cannot read state object 0x' + child[1:].hex())
        db.execute('INSERT INTO kv(k,v) VALUES(?,?)', (child, table[child]))
        db.commit()
        assert audit_state('latest') == tip
        # Child zero belongs to the calling thread. Damage the next child
        # to check that a worker error also suppresses the success record.
        assert root[36] == 0xa0
        sibling = b's' + root[37:69]
        assert db.execute('UPDATE kv SET v=? WHERE k=?', (b'\xc0', sibling)).rowcount == 1
        db.commit()
        audit_state('latest', '--jobs', '4', error='corrupt state object 0x' + sibling[1:].hex())
        db.execute('UPDATE kv SET v=? WHERE k=?', (table[sibling], sibling))
        db.commit()
        assert audit_state('latest', '--jobs', '4') == tip
        mid = table[b'n23']
        for key, value, error in [
            (b'n21', table[b'n20'], 'wrong audit predecessor'),
            (b'n23', table[b'n22'], 'inconsistent canonical block'),
            (b'n24', table[b'n25'], 'wrong audit successor'),
            (b'r' + mid, b'\xc1\x80', 'stored receipts'),
            (b'td0x' + mid.hex().encode(), bytes(32), 'inconsistent historical difficulty'),
        ]:
            assert db.execute('UPDATE kv SET v=? WHERE k=?', (value, key)).rowcount == 1
            db.commit()
            assert json.loads(subprocess.check_output(status)) == summary
            audit('--from', '23', '--through', '23', error=error)
            db.execute('UPDATE kv SET v=? WHERE k=?', (table[key], key))
            db.commit()
        # Shift the entire audited range and its starting total by one.
        # Include one more neighbor so only the opposite boundary detects it.
        for heights, error in [
            (range(22, 42), 'inconsistent audit parent difficulty'),
            (range(21, 41), 'inconsistent audit successor difficulty'),
        ]:
            keys = [b'td0x' + table[f'n{n}'.encode()].hex().encode() for n in heights]
            for key in keys:
                shifted = (int.from_bytes(table[key], 'big') + 1).to_bytes(32, 'big')
                assert db.execute('UPDATE kv SET v=? WHERE k=?', (shifted, key)).rowcount == 1
            db.commit()
            assert json.loads(subprocess.check_output(status)) == summary
            audit('--from', '23', '--through', '40', '--jobs', '4', error=error)
            db.executemany('UPDATE kv SET v=? WHERE k=?', [(table[k], k) for k in keys])
            db.commit()
        assert audit('--from', '23', '--through', '40', '--jobs', '4') == part
        assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == expected

    if not legacy:
        # Existing blocks consume no slots. Seven complete groups of 17
        # survive a bad seal in the eighth, even with asynchronous lookahead.
        alternate = work / 'interval'
        run(rows[0], jobs=1, data=alternate, extra=('--commit-interval', '1', '--cache-mib', '1'))
        run(rows[0] + invalid_next, 'Ethash seal', data=alternate, extra=('--commit-interval', '17'))
        tip = json.loads(subprocess.check_output([*status[:-1], alternate]))
        assert tip['number'] == 1 + 7 * 17, tip
        # Extend a stopped full archive without publishing any new data to it.
        child = work / 'from120'
        emitted = history(alternate, '--export-overlay', child)
        flags = ('--checkpoint-id', emitted['checkpointId'], '--state-source', alternate)
        history(child, '--status', *flags[:2], *source, error='wrong history overlay source')
        run(b''.join(rows[120:-1]) + corrupt_nonce(rows[-1]), 'Ethash seal', data=child, extra=flags)
        assert history(child, '--status', *flags)['hash'] == tip['hash']
        sub = run(b''.join(rows[120:]), data=child, extra=flags)
        assert sub['imported'] == 10 and all(sub[k] == v for k, v in summary.items())
        assert history(child, '--audit', *flags) == audit('--from', '121')
        assert history(child, '--audit-state', 'latest', *flags) == audit_state('latest')
        portable = work / 'portable'
        exported = history(child, '--export-checkpoint', portable, '--jobs', '8', *flags)
        assert exported['checkpointId'] == pin[1]
        assert history(portable, '--audit-state', 'latest', *pin) == audit_state('latest')
        # An overlay and the full source at the same tip must export the
        # same keys, markers and bytes regardless of rowid or page layout.
        with closing(sqlite3.connect(portable / 'chain.sqlite')) as saved:
            assert saved.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == checkpoint_rows
        assert history(alternate, '--status') == tip
        # Keep the exact source tip for read-only overlay queries after
        # the original archive advances. Use the exported ID independently.
        frozen = work / 'frozen'
        frozen.mkdir()
        with closing(sqlite3.connect(alternate / 'chain.sqlite')) as src, \
                closing(sqlite3.connect(frozen / 'chain.sqlite')) as dst:
            src.backup(dst)
            # The single-file backup has no WAL sidecars on a read-only open.
            assert dst.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
        (work / 'anchor.json').write_text(json.dumps(emitted))
        extension = work / 'portable120'
        serial = history(frozen, '--export-checkpoint', extension)
        assert serial['checkpointId'] == flags[1]
        # Build a second independent overlay without copying the state.
        # Nothing in the read-only checkpoint may change across restart.
        immutable = work / 'immutable120'
        parallel = history(frozen, '--export-checkpoint', immutable, '--jobs', '8')
        assert parallel == serial
        with closing(sqlite3.connect(extension / 'chain.sqlite')) as a, \
                closing(sqlite3.connect(immutable / 'chain.sqlite')) as b:
            query = 'SELECT k,v FROM kv ORDER BY k'
            assert a.execute(query).fetchall() == b.execute(query).fetchall()
        before = hashlib.sha256((immutable / 'chain.sqlite').read_bytes()).digest()
        assert hashlib.sha256((extension / 'chain.sqlite').read_bytes()).digest() == before
        borrowed = work / 'borrowed120'
        borrowed_pin = (*flags[:2], '--state-source', immutable)
        meta = history(immutable, '--export-overlay', borrowed, *flags[:2])
        assert meta['requiresStateSource'] and meta['checkpointId'] == flags[1]
        assert history(borrowed, '--audit-state', 'latest', *borrowed_pin) == history(
            frozen, '--audit-state', 'latest')
        assert run(b''.join(rows[120:]), data=borrowed, extra=borrowed_pin) == sub
        assert history(borrowed, '--audit', *borrowed_pin) == audit('--from', '121')
        assert history(borrowed, '--audit-state', 'latest', *borrowed_pin) == audit_state('latest')
        assert hashlib.sha256((immutable / 'chain.sqlite').read_bytes()).digest() == before
        history(borrowed, '--status', *flags[:2], '--state-source', child,
                error='requires --state-source')

        # Split the same ten blocks across two writers. Both source paths
        # and pins must be supplied again on every independent reopen.
        middle, leaf = work / 'middle125', work / 'leaf125'
        history(immutable, '--export-overlay', middle, *flags[:2])
        extend = ('--export-overlay', leaf, '--extend-overlay')
        history(middle, *borrowed_pin, *extend, error='requires an extended history overlay')
        assert not leaf.exists()
        first_half = run(b''.join(rows[120:125]), data=middle, extra=borrowed_pin)
        assert first_half['imported'] == 5 and first_half['hash'] == '0x' + table[b'n125'].hex()
        middle_digest = hashlib.sha256((middle / 'chain.sqlite').read_bytes()).digest()
        history(middle, *borrowed_pin, '--export-overlay', leaf, error='requires a full')
        history(middle, *borrowed_pin, *extend, *limit, error=space_error)
        assert not leaf.exists()
        meta = history(middle, *borrowed_pin, *extend)
        assert meta['requiresStateSource'] and meta['requiresStateParent']
        assert meta['stateParentId'] == flags[1] and meta['checkpointId'] != flags[1]
        assert all(meta[k] == first_half[k] for k in summary)
        assert not list(leaf.glob('building*'))
        current = ('--checkpoint-id', meta['checkpointId'])
        prior = ('--state-source', middle)
        parent = ('--state-parent', immutable, '--state-parent-id', flags[1])
        pair = (*current, *prior, *parent)
        snapshot = work / 'snapshot125'
        assert history(middle, '--export-checkpoint', snapshot, *borrowed_pin)['checkpointId'] == current[1]
        # Neither a matching standalone checkpoint nor a different overlay
        # anchored at 120 and advanced through 130 substitutes for the pair.
        history(leaf, '--status', *current, '--state-source', snapshot, error='requires --state-parent')
        history(leaf, '--status', *current, '--state-source', borrowed, *parent,
                error='wrong history overlay source')
        history(leaf, '--status', *current, *prior, error='requires --state-source')
        history(leaf, '--status', *current, *prior, *parent[:2], error='requires --state-parent-id')
        history(leaf, '--status', *current, *prior, *parent[2:], error='requires --state-parent')
        history(leaf, '--status', *current, *parent, error='requires --state-source')
        history(leaf, '--status', *flags[:2], *prior, *parent, error='wrong mainnet checkpoint')
        wrong_parent = (*current, *prior, *parent[:-1], current[1])
        run(rows[125], 'wrong mainnet checkpoint', data=leaf, extra=wrong_parent)
        for alias in (middle, leaf):
            history(leaf, '--status', *current, *prior, '--state-parent', alias, *parent[2:],
                    error='own source')
        status125 = history(leaf, '--status', *pair)
        assert status125['number'] == status125['checkpointNumber'] == 125
        assert status125['checkpointId'] == current[1] and status125['stateParentId'] == flags[1]
        assert status125['requiresStateSource'] and status125['requiresStateParent']
        assert history(leaf, '--audit-state', 'latest', *pair) == audit_state('125')
        # An invalid last seal rolls the entire new group back. Reopen for
        # import and again for verification, including independent readers.
        run(b''.join(rows[125:-1]) + corrupt_nonce(rows[-1]), 'Ethash seal', data=leaf, extra=pair)
        assert history(leaf, '--status', *pair) == status125
        suffix = run(b''.join(rows[125:]), data=leaf, extra=(*pair, '--audit-import'))
        assert suffix['imported'] == 5 and all(suffix[k] == v for k, v in summary.items())
        assert suffix['audit'] == history(leaf, '--audit', *pair) == audit('--from', '126')
        history(leaf, '--audit', '--from', '125', *pair, error='predates retained')
        assert history(leaf, '--audit-state', 'latest', '--jobs', '4', *pair) == audit_state('latest')
        # The full archive at exactly the original pin also works. Relocating
        # this source cannot depend on a path recorded in either overlay.
        full_parent = (*current, *prior, '--state-parent', frozen, *parent[2:])
        assert history(leaf, '--audit-state', 'latest', *full_parent) == audit_state('latest')
        rejected = work / 'third-layer'
        history(leaf, *pair, '--export-overlay', rejected, '--extend-overlay',
                error='cannot extend a paired history overlay')
        assert not rejected.exists()
        standalone = work / 'collapsed'
        assert history(leaf, *pair, '--export-checkpoint', standalone)['checkpointId'] == pin[1]
        assert history(standalone, '--audit-state', 'latest', *pin) == audit_state('latest')
        with closing(sqlite3.connect(standalone / 'chain.sqlite')) as saved:
            assert saved.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == checkpoint_rows
        assert hashlib.sha256((immutable / 'chain.sqlite').read_bytes()).digest() == before
        assert hashlib.sha256((middle / 'chain.sqlite').read_bytes()).digest() == middle_digest

        assert run(b''.join(rows[120:]), data=extension, extra=flags[:2]) == sub
        history(borrowed, '--status', *flags[:2], '--state-source', extension,
                error='wrong history overlay source')
        history(extension, '--export-overlay', work / 'extended-layer', *flags[:2],
                error='unextended portable checkpoint')
        assert not (work / 'extended-layer').exists()
        recovered = run(b''.join(rows), data=alternate, extra=wide)
        history(child, '--status', *flags, error='wrong history overlay source')
        assert history(portable, '--audit-state', 'latest', *pin) == audit_state('latest')
        assert recovered['alreadyPresent'] == 120 and recovered['imported'] == 10
        assert all(recovered[k] == v for k, v in summary.items())
        with closing(sqlite3.connect(alternate / 'chain.sqlite')) as db:
            assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            assert db.execute('SELECT k,v FROM kv ORDER BY k').fetchall() == expected
    return expected


def archive(client, work):
    db = work / 'db'
    genesis = work / 'genesis.json'
    database = db / 'chain.sqlite'
    original = hashlib.sha256(database.read_bytes()).digest()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = [client, 'serve', '--mainnet-archive', '--genesis', genesis, '--data', db, '--port', '0']
    command = [*base, '--rpc-port', str(port)]

    def reject(args, error=''):
        res = subprocess.run(args, capture_output=True, text=True, timeout=10)
        assert res.returncode and error in res.stderr, (args, res.stderr)

    reject(base, '--rpc-port')
    reject([*command, '--data', work / 'compact'], 'requires --checkpoint-id')
    pin = ['--checkpoint-id', json.loads((work / 'anchor.json').read_text())['checkpointId']]
    source = ['--state-source', work / 'frozen']
    partial = [*command, '--data', work / 'portable120', *pin]
    layer = [*command, '--data', work / 'from120', *pin]
    reject([*command, *pin], 'wrong mainnet checkpoint')
    reject([*partial, *pin], 'duplicate --checkpoint-id')
    reject([*partial, *source], 'requires a history overlay')
    reject([*partial[:-1], '0x' + 'ab' * 32], 'wrong mainnet checkpoint')
    reject([*layer, '--state-source', db], 'wrong history overlay source')
    reject([*layer, *source, *source], 'one --state-source')
    reject([*layer, '--state-source', work / 'from120'], 'own source')
    reject(layer, 'requires --state-source')
    reject([*layer[:-2], *source], 'requires --checkpoint-id')
    reject([arg for arg in partial if arg != '--mainnet-archive'], 'requires --mainnet-archive')
    for conflict in (['--testing'], ['--graphql'], ['--rpc-trace'], ['--allow-loopback-admin'],
                     ['--sync', 'snap'], ['--retain-states', '4'], ['--p2p-port', '30303'],
                     ['--wallet-key', 'unavailable'], ['--jwt', 'unavailable']):
        reject([*command, *conflict], 'read-only operation')
    missing = work / 'absent'
    reject([*command, '--data', missing])
    assert not missing.exists()
    wrong = work / 'wrong.json'
    spec = json.loads(genesis.read_bytes())
    wrong.write_text(json.dumps(dict(spec, nonce='0x43')))
    reject([*command, '--genesis', wrong], 'configuration mismatch')
    spec['config']['grayGlacierBlock'] += 1
    wrong.write_text(json.dumps(spec))
    reject([*command, '--genesis', wrong], 'wrong mainnet fork')

    def request(body):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            connection.request('POST', '/', json.dumps(body), {'Content-Type': 'application/json'})
            response = connection.getresponse()
            assert response.status == 200, response.status
            return json.loads(response.read())
        finally:
            connection.close()

    def rpc(method, *args):
        response = request(dict(jsonrpc='2.0', method=method, id=1, params=args))
        assert response['id'] == 1 and 'result' in response, response
        return response['result']

    @contextmanager
    def listening(args, shutdown=signal.SIGTERM):
        proc = subprocess.Popen(args, stderr=subprocess.PIPE, text=True)
        try:
            assert select.select([proc.stderr], [], [], 10)[0], 'archive startup timed out'
            line = proc.stderr.readline().strip()
            assert line == f'listening 127.0.0.1:{port}', line
            yield
        finally:
            proc.send_signal(shutdown)
            status = proc.wait(timeout=10)
            proc.stderr.close()
            assert status == 0, status

    with listening(command, signal.SIGINT):
        assert rpc('eth_chainId') == '0x1' and rpc('eth_blockNumber') == '0x82'
        assert rpc('eth_capabilities')['state']['oldestBlock'] == '0x0'
        assert rpc('debug_getAccessibleState', '0x0', 'latest') == 0
        assert rpc('debug_getAccessibleState', 'latest', '0x0') == 130
        assert rpc('eth_protocolVersion') == '0x47'
        origin = rpc('eth_getBlockByNumber', 'earliest', False)
        assert origin['hash'] == '0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3'
        assert origin['difficulty'] == origin['totalDifficulty'] == '0x400000000'
        first = rpc('eth_getBlockByNumber', '0x1', False)
        assert first['parentHash'] == origin['hash'] and 'baseFeePerGas' not in first
        assert first['hash'] == '0x88e96d4537bea4d9c05d12549907b32561d3bf31f45aae734cdc119f13406cb6'
        assert first['totalDifficulty'] == '0x7ff800000'
        assert rpc('eth_getBlockByHash', first['hash'], True) == first
        assert rpc('eth_getBlockByNumber', '0x83', False) is None
        assert rpc('eth_getBlockByNumber', 'finalized', False) is None
        head = rpc('eth_getBlockByNumber', 'latest', False)
        assert head['number'] == '0x82' and int(head['totalDifficulty'], 16) > int(first['totalDifficulty'], 16)
        assert rpc('erigon_blockNumber') == head['number']
        assert rpc('erigon_forks')['genesis'] == origin['hash']
        raw = bytes.fromhex(rpc('debug_getRawBlock', '0x1')[2:])
        assert len(raw) == int(first['size'], 16) and (work / 'segment.rlp').read_bytes().startswith(raw)
        assert rpc('debug_getRawReceipts', '0x1') == rpc('eth_getBlockReceipts', '0x1') == []
        assert rpc('eth_getTransactionReceipt', '0x' + '00' * 32) is None
        assert rpc('erigon_getLogsByHash', first['hash']) == []
        assert rpc('erigon_getBlockReceiptsByBlockHash', first['hash']) == []
        assert rpc('erigon_getLatestLogs', {}, dict(logCount=1)) == []
        assert rpc('erigon_getLogs', {}) == []
        assert rpc('eth_getLogs', dict(fromBlock='earliest', toBlock='latest')) == []
        three = rpc('eth_getBlockByNumber', '0x3', False)
        assert rpc('eth_getUncleCountByBlockHash', three['hash']) == '0x1'
        uncle = rpc('eth_getUncleByBlockNumberAndIndex', '0x3', '0x0')
        assert uncle['number'] == '0x1' and three['uncles'] == [uncle['hash']]
        assert uncle['parentHash'] == origin['hash'] and uncle['hash'] != first['hash']
        miner = first['miner']
        assert rpc('eth_getBalance', miner, 'earliest') == '0x0'
        tag = dict(blockHash=first['hash'], requireCanonical=True)
        assert rpc('eth_getBalance', miner, tag) == hex(5 * 10**18)
        proof = rpc('eth_getProof', miner, ['0x0'], tag)
        assert proof['accountProof'] and proof['balance'] == hex(5 * 10**18)
        assert proof['storageProof'][0]['value'] == '0x0'
        opening = rpc('eth_getBlockByNumber', '0x78', True)
        proofs = [rpc('eth_getProof', miner, ['0x0'], height) for height in ('0x78', 'latest')]

        # A mixed JSON-RPC batch cannot enter an Engine, wallet, or mutating path.
        blocked = ['engine_exchangeCapabilities', 'admin_prune', 'admin_addPeer', 'eth_newFilter',
                   'eth_sendRawTransaction', 'eth_sendRawTransactionSync', 'eth_call', 'eth_sign',
                   'eth_sendTransaction', 'debug_traceCall', 'testing_commitBlockV1']
        batch = [dict(jsonrpc='2.0', id=i, method=m, params=[]) for i, m in
                 enumerate(['eth_blockNumber', *blocked])]
        replies = {r['id']: r for r in request(batch)}
        assert replies[0]['result'] == '0x82'
        for i in range(1, len(batch)):
            assert replies[i]['error']['code'] == -32601, (batch[i], replies[i])
    def files():
        return {name: hashlib.sha256((work / name / 'chain.sqlite').read_bytes()).digest()
                for name in ('from120', 'frozen', 'portable120', 'immutable120', 'borrowed120')}

    before = files()
    borrowed = [*command, '--data', work / 'borrowed120', *pin, '--state-source', work / 'immutable120']
    for args in (partial, [*layer, *source], borrowed):
        with listening(args):
            bounds = rpc('eth_capabilities')
            assert rpc('debug_getAccessibleState', '0x0', 'latest') == 120
            assert rpc('debug_getAccessibleState', '0x78', '0x77') == 120
            assert bounds['head'] == dict(number='0x82', hash=head['hash'])
            for name, floor in [('blocks', 114), ('state', 120), ('stateproofs', 120),
                                ('tx', 121), ('logs', 121), ('receipts', 121)]:
                assert bounds[name] == dict(disabled=False, oldestBlock=hex(floor))
            assert rpc('eth_getBlockByNumber', 'latest', False) == head
            assert rpc('eth_getBlockByHash', opening['hash'], True) == opening
            assert rpc('eth_getHeaderByNumber', '0x71')['number'] == '0x71'
            assert rpc('eth_getBlockByNumber', '0x71', False) is None
            assert rpc('eth_getBlockByNumber', '0x72', False)['number'] == '0x72'
            prev = rpc('erigon_getHeaderByNumber', '0x71')
            first = rpc('erigon_getHeaderByNumber', 'earliest')
            assert first['number'] == '0x72'
            assert rpc('erigon_getHeaderByHash', first['hash']) == first
            assert rpc('ots_getHeaderByNumber', 114) == first
            by_time = 'erigon_getBlockByTimestamp'
            assert rpc(by_time, 0, False)['number'] == '0x0'
            assert rpc(by_time, int(prev['timestamp'], 16) + 1, False)['hash'] == first['hash']
            assert rpc(by_time, head['timestamp'], False) == head
            assert rpc('eth_getBlockReceipts', '0x78') is None
            assert rpc('eth_getBlockReceipts', '0x79') == []
            assert rpc('eth_getLogs', dict(fromBlock='0x79', toBlock='latest')) == []
            assert [rpc('eth_getProof', miner, ['0x0'], h) for h in ('0x78', 'latest')] == proofs
            for method, params, code in [
                    (by_time, [prev['timestamp'], False], 4444),
                    ('eth_getBalance', [miner, '0x77'], -32000),
                    ('eth_getProof', [miner, [], '0x77'], 4444),
                    ('eth_getLogs', [dict(fromBlock='0x78')], 4444),
                    ('eth_sendRawTransaction', [], -32601),
                    ('engine_exchangeCapabilities', [], -32601)]:
                reply = request(dict(jsonrpc='2.0', id=1, method=method, params=params))
                assert reply['error']['code'] == code, reply
        assert files() == before
    for name in before:
        assert not (work / name / 'jwt.hex').exists() and not (work / name / 'nodekey.hex').exists()
    assert not (db / 'jwt.hex').exists() and not (db / 'nodekey.hex').exists()
    assert hashlib.sha256(database.read_bytes()).digest() == original

    # A matching genesis alone is insufficient if the archive has lost its TD record.
    damaged = work / 'damaged'
    damaged.mkdir()
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as src, \
            sqlite3.connect(damaged / 'chain.sqlite') as dst:
        src.backup(dst)
        dst.execute('DELETE FROM kv WHERE k=?', [('td' + head['hash']).encode()])
    reject([*command, '--data', damaged], 'missing historical difficulty')
    # Put two real post-Merge tip headers into the disposable database without
    # their canonical mappings. Opening must decode and hash-check each header
    # under its own layout before rejecting the deliberately missing index.
    fixtures = Path('.cache/refs/nimbus-eth1/verified_proxy/tests/data')
    fields = ('parentHash sha3Uncles miner stateRoot transactionsRoot receiptsRoot logsBloom '
              'difficulty number gasLimit gasUsed timestamp extraData mixHash nonce baseFeePerGas '
              'withdrawalsRoot blobGasUsed excessBlobGas parentBeaconBlockRoot').split()
    quantities = {'difficulty', 'number', 'gasLimit', 'gasUsed', 'timestamp', 'baseFeePerGas',
                  'blobGasUsed', 'excessBlobGas'}
    for fork, height in [('Shanghai', 17034870), ('Cancun', 19426587)]:
        header = json.loads((fixtures / f'{fork}.json').read_bytes())
        assert int(header['number'], 16) == height
        block_hash = bytes.fromhex(header['hash'][2:])
        encoded = rlp([int(header[key], 16) if key in quantities else bytes.fromhex(header[key][2:])
                       for key in fields if key in header])
        with sqlite3.connect(damaged / 'chain.sqlite') as dst:
            dst.executemany('INSERT OR REPLACE INTO kv VALUES(?, ?)',
                            [(b'latest', block_hash), (b'h' + block_hash, encoded)])
        reject([*command, '--data', damaged], 'noncanonical history head')
    print('Mainnet archive read-only RPC, historical rewards, ommers and isolation passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path)
    client = parser.parse_args().client.resolve()
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as legacy:
        current = test(client, Path(folder))
        for name in ('genesis.json', 'segment.rlp'):
            (Path(legacy) / name).write_bytes((Path(folder) / name).read_bytes())
        original = test(client, Path(legacy), legacy=True)
        assert original == current
        print('Mainnet history validated both layouts, repack, rollback and restart,', len(current), 'rows')
        archive(client, Path(folder))
